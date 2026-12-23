"""Desktop MCP pull-worker lease bridge for Team Up v0.7.3.

Provides exact per-role isolation (default `kimiwork`; optionally extended via
`TEAMUP_MCP_PULL_ROLES`), long-poll card waiting without idle token burn, lease
heartbeats, and Option A in-place hot self-repair (up to 3 submit attempts) that
preserves readonly mounts and the repository worktree across retries.
"""
from __future__ import annotations

from contextlib import contextmanager
import contextvars
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Sequence

from trisession.headless_job import JobDrainUnverified, JobLaunchUnstarted
from trisession.readable_diff import _redact_document_checked, redact_secrets_only

from . import BUILTIN_PULL_ROLES, SUPPORTED_ROLES
from .adapters import get_registry
from .artifacts import normalize_artifact_type
from .context_budget import extract_first_line_conclusion
from .docker_verify import (
    REMOTE_ISOLATED_VERIFY_ROLES,
    call_isolated_verify_checker,
    commands_have_node_git_requirement,
    commands_need_git_binary,
    probe_docker_verify_for_commands,
    probe_docker_verify_runtime,
    required_docker_verify_images,
)
from .runtime import (
    VerifyResult,
    _has_link_or_reparse_in_tree,
    _path_within_allowed,
    _strip_dot_slash,
    classify_out_of_scope_path,
    format_scope_mismatch_summary,
)
from .store import StoreError


_PULL_ROLE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_RESERVED_PULL_ROLES = frozenset((
    "user", "lead", "coordinator", "system", "all", "default", "none", "worker", "advisor",
))
_DEFAULT_PULL_ROLES = frozenset(BUILTIN_PULL_ROLES)
GEMINIWEB_MAX_PROJECTS = 10
GEMINIWEB_PER_PROJECT_CONCURRENCY = 10
GEMINIWEB_MAX_CONCURRENCY = 100
DEFAULT_PULL_ROLE_CONCURRENCY = 1
_MAX_SUBMIT_ATTEMPTS = 3
_LEASE_EXTEND_CAP_SEC = 5400.0
_ROLE_CONNECT_WINDOW_SEC = 90.0
_HANDOFF_MAX_CHARS = 1800
_SUMMARY_MAX_CHARS = 600
_POLICY_SCAN_SUMMARY_MAX_CHARS = 8000
_MCP_VERIFY_TOTAL_TIMEOUT_SEC = 540.0
_SETTLEMENT_RETRY_INTERVAL_SEC = 2.0
_WS_MAX_LIST_ENTRIES = 500
_WS_MAX_SCAN_ENTRIES = 20_000
_WS_MAX_READ_BYTES = 2 * 1024 * 1024
_WS_MAX_READ_LINES = 800
_WS_MAX_OUTPUT_BYTES = 48 * 1024
_WS_MAX_EDIT_BYTES = 512 * 1024
_WS_MAX_EDIT_FILE_BYTES = 2 * 1024 * 1024
_WS_SKIP_DIRS = frozenset((".git", "node_modules", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache"))
_WS_SENSITIVE_DIRS = frozenset((".git", ".aws", ".ssh", ".githooks", ".husky"))
_WS_SENSITIVE_NAMES = frozenset((
    "cli-session.json", "remote-mcp-auth.json", ".env", ".npmrc", ".pypirc", "credentials.json",
))
_WS_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm", ".db", ".db-wal", ".db-shm")
_WS_SENSITIVE_PREFIXES = (".env.", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "teamup.db")
_WIN_RESERVED_DEVICE_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])$", re.IGNORECASE)
_WAIT_PROBE_CACHE: contextvars.ContextVar[dict[tuple[str, ...], tuple[bool, str]] | None] = contextvars.ContextVar(
    "_WAIT_PROBE_CACHE",
    default=None,
)
_REMOTE_POLICY_EXCLUDE_CODES = frozenset((
    "ambiguous_redaction_denied",
    "sensitive_path_denied",
    "symlink_path_denied",
    "binary_file_denied",
    "verify_sandbox_missing_git",
    "remote_env_blocked",
))
_STRUCTURED_REASON_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
_REMOTE_POLICY_CODE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])("
    + "|".join(re.escape(c) for c in sorted(_REMOTE_POLICY_EXCLUDE_CODES))
    + r")(?![A-Za-z0-9_])"
)
_REMOTE_ENV_BLOCK_RE = re.compile(
    r"(?:lacks?\s+['\"`]?git\b"
    r"|no such file or directory:\s*['\"`]?git"
    r"|unfixable\s+environment"
    r"|missing_git"
    r"|git\s+(?:binary\s+)?(?:is\s+)?(?:missing|not\s+found|unavailable)"
    r"|command\s+not\s+found[^\n]{0,40}\bgit\b)",
    re.IGNORECASE,
)
_REMOTE_VERIFY_FAIL_RE = re.compile(
    r"(?:verifyCommands|verify_hook|pytest|unittest|CR\s+byte)",
    re.IGNORECASE,
)

def _is_sensitive_workspace_path(rel: str) -> bool:
    clean = _strip_dot_slash(str(rel or "")).replace("\\", "/")
    parts = [p.rstrip(". ").casefold() for p in clean.split("/") if p and p != "."]
    if not parts:
        return False
    if any(p in _WS_SENSITIVE_DIRS for p in parts):
        return True
    base = parts[-1]
    if base in _WS_SENSITIVE_NAMES:
        return True
    if base.endswith(_WS_SENSITIVE_SUFFIXES):
        return True
    if base.startswith(_WS_SENSITIVE_PREFIXES):
        return True
    return False


def _resolve_jailed_relpath(
    root_dir: Path,
    raw_path: str,
    *,
    allow_empty: bool = False,
    require_exists: bool = False,
) -> tuple[str, Path]:
    if not isinstance(raw_path, str):
        raise StoreError("invalid_workspace_path", "文件路径必须为字符串", status=400)
    if "\x00" in raw_path or re.search(r"[\x00-\x1f\x7f]", raw_path):
        raise StoreError("invalid_workspace_path", "文件路径包含非法控制字符", status=400)
    norm = raw_path.strip().replace("\\", "/")
    if norm in ("", ".", "./"):
        if allow_empty:
            return "", root_dir.resolve()
        raise StoreError("invalid_workspace_path", "文件路径不能为空", status=400)
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise StoreError("invalid_workspace_path", "禁止使用绝对路径或盘符路径", status=400)
    rel = _strip_dot_slash(norm).rstrip("/")
    parts = [p for p in rel.split("/") if p and p != "."]
    if not parts:
        if allow_empty:
            return "", root_dir.resolve()
        raise StoreError("invalid_workspace_path", "文件路径不能为空", status=400)
    if ".." in parts:
        raise StoreError("invalid_workspace_path", "禁止使用父目录穿越路径 (..)", status=400)
    for part in parts:
        if ":" in part:
            raise StoreError("invalid_workspace_path", f"禁止使用含冒号/NTFS ADS 的路径段: {part}", status=403)
        if part.endswith((".", " ")):
            raise StoreError("invalid_workspace_path", f"禁止使用末尾带点或空格的路径段: {part}", status=400)
        stem = part.split(".", 1)[0]
        if _WIN_RESERVED_DEVICE_RE.fullmatch(stem):
            raise StoreError("invalid_workspace_path", f"禁止使用 Windows 保留设备名路径: {part}", status=403)
    rel_clean = "/".join(parts)
    if _is_sensitive_workspace_path(rel_clean):
        raise StoreError("sensitive_path_denied", f"禁止访问敏感文件或目录: {rel_clean}", status=403)
    if _has_link_or_reparse_in_tree(root_dir, rel_clean):
        raise StoreError("symlink_path_denied", f"禁止访问符号链接或重解析点路径: {rel_clean}", status=403)
    root_resolved = root_dir.resolve()
    full_path = root_dir.joinpath(*parts)
    if full_path.exists() or full_path.is_symlink():
        try:
            st_raw = full_path.lstat()
        except OSError as exc:
            raise StoreError("invalid_workspace_path", f"无法读取路径元数据: {rel_clean}", status=400) from exc
        if stat.S_ISLNK(st_raw.st_mode) or bool(getattr(st_raw, "st_file_attributes", 0) & 0x400):
            raise StoreError("symlink_path_denied", f"禁止访问符号链接或重解析点路径: {rel_clean}", status=403)
        try:
            full_resolved = full_path.resolve(strict=True)
        except OSError as exc:
            raise StoreError("invalid_workspace_path", f"无法解析路径: {rel_clean}", status=400) from exc
        if not full_resolved.is_relative_to(root_resolved):
            raise StoreError("path_outside_workspace", f"路径超出工作区范围: {rel_clean}", status=403)
        return rel_clean, full_path
    if require_exists:
        raise StoreError("file_not_found", f"未找到文件: {rel_clean}", status=404)
    # Check deepest existing ancestor stays within root_resolved.
    probe = full_path.parent
    while not probe.exists():
        if probe == probe.parent:
            break
        probe = probe.parent
    try:
        if not probe.resolve(strict=True).is_relative_to(root_resolved):
            raise StoreError("path_outside_workspace", f"路径超出工作区范围: {rel_clean}", status=403)
    except OSError as exc:
        raise StoreError("invalid_workspace_path", f"无法解析父目录: {rel_clean}", status=400) from exc
    return rel_clean, full_path


_FP_SKIP_DIRS = frozenset((".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"))


def _is_link_or_reparse_stat(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _git_blob_sha1(raw_bytes: bytes) -> str:
    header = f"blob {len(raw_bytes)}\0".encode("ascii")
    return hashlib.sha1(header + raw_bytes).hexdigest()


def _git_allows_crlf_normalization(worktree_path: str, rel: str) -> bool:
    """Return True only when Git actually normalizes CRLF->LF for `rel` in `worktree_path`."""
    try:
        git_env = {**os.environ, "LC_ALL": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0"}
        run_kw: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": git_env,
            "timeout": 5,
            "check": False,
        }
        if os.name == "nt":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        attr_proc = subprocess.run(
            ["git", "-C", str(worktree_path), "check-attr", "text", "eol", "--", rel],
            **run_kw,
        )
        # Fail closed on git check-attr failure (never fall through to global core.autocrlf).
        if attr_proc.returncode != 0:
            return False
        attrs: dict[str, str] = {}
        for line in (attr_proc.stdout or "").splitlines():
            parts = line.rsplit(": ", 2)
            if len(parts) == 3:
                attrs[parts[1].strip().lower()] = parts[2].strip().lower()
        text_attr = attrs.get("text", "unspecified")
        eol_attr = attrs.get("eol", "unspecified")
        if text_attr == "unset":
            return False
        if text_attr in ("set", "auto"):
            return True
        if eol_attr in ("lf", "crlf"):
            return True
        cfg_proc = subprocess.run(
            ["git", "-C", str(worktree_path), "config", "--get", "core.autocrlf"],
            **run_kw,
        )
        if cfg_proc.returncode == 0:
            return (cfg_proc.stdout or "").strip().lower() in ("true", "input")
    except Exception:
        pass
    return False


def _git_hash_object_bytes(worktree_path: str, rel: str, raw_bytes: bytes) -> str | None:
    """Compute Git's exact blob object id for `raw_bytes` at `rel` (applies clean filters/attrs)."""
    try:
        git_env = {**os.environ, "LC_ALL": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0"}
        run_kw: dict[str, Any] = {
            "input": raw_bytes,
            "capture_output": True,
            "env": git_env,
            "timeout": 5,
            "check": False,
        }
        if os.name == "nt":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            ["git", "-C", str(worktree_path), "hash-object", "--stdin", f"--path={rel}"],
            **run_kw,
        )
        if int(getattr(proc, "returncode", 1) or 0) != 0:
            return None
        raw_out = getattr(proc, "stdout", b"") or b""
        if isinstance(raw_out, bytes):
            oid = raw_out.decode("utf-8", errors="replace").strip().lower()
        else:
            oid = str(raw_out).strip().lower()
        if len(oid) in (40, 64) and all(ch in "0123456789abcdef" for ch in oid):
            return oid
        return None
    except Exception:
        return None


def _fingerprint_scoped_worktree(
    worktree_path: str,
    paths: list[str],
    linked_mounts: Any = None,
    *,
    blob_hashes_out: dict[str, set[str]] | None = None,
    snapshot_hashes_out: dict[str, str] | None = None,
    modes_out: dict[str, str] | None = None,
    from_git_candidates: bool = False,
    eff_base: str = "",
    attempt_committed: bool = False,
) -> str:
    """Deterministic stdlib-only SHA-256 fingerprint over scoped worktree paths."""
    root = str(worktree_path or "")
    records: dict[str, list[Any]] = {}
    skip_mounts: set[str] = set()
    if isinstance(linked_mounts, (list, tuple, set)):
        for m in linked_mounts:
            rel_m = str(m or "").strip().replace("\\", "/").strip("/")
            if rel_m:
                skip_mounts.add(rel_m.lower())

    def _is_skipped_mount(rel: str) -> bool:
        low = rel.lower()
        return any(low == m or low.startswith(m + "/") for m in skip_mounts)

    root_has_git = bool(root) and os.path.exists(os.path.join(root, ".git"))

    def _record_missing(rel: str) -> None:
        records[rel] = ["missing"]
        if blob_hashes_out is not None:
            blob_hashes_out[rel] = {"<deleted>"}
        if snapshot_hashes_out is not None:
            snapshot_hashes_out[rel] = "<deleted>"
        if modes_out is not None and root_has_git:
            modes_out[rel] = "<deleted>"

    def _raise_unavailable(rel: str, exc: OSError) -> None:
        raise StoreError(
            "mcp_state_unavailable",
            f"暂无法读取候选文件以校验一致性: {rel}",
            status=503,
            details={"attemptCommitted": True} if attempt_committed else None,
        ) from exc

    def _handle_read_error(rel: str, exc: OSError) -> None:
        if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            _record_missing(rel)
            return
        _raise_unavailable(rel, exc)

    def _norm_parts(raw: str) -> tuple[list[str], bool, bool]:
        text = str(raw or "").strip().replace("\\", "/")
        if text in ("*", ".", "./", "**", "/**"):
            return [], True, True
        recursive = text.endswith("/**")
        dir_hint = text.endswith("/")
        if text.endswith("/**"):
            text = text[:-3]
        parts = [seg for seg in text.split("/") if seg not in ("", ".")]
        return parts, recursive, dir_hint

    git_env = {**os.environ, "LC_ALL": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0"}
    mode_cache: dict[str, Any] = {"filemode": None}

    def _run_git_text(*args: str) -> str:
        run_kw: dict[str, Any] = {
            "capture_output": True,
            "env": git_env,
            "timeout": 5,
            "check": False,
        }
        if os.name == "nt":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(["git", "-C", root, *args], **run_kw)
        except Exception:
            return ""
        if int(getattr(proc, "returncode", 1) or 0) != 0:
            return ""
        raw_out = getattr(proc, "stdout", "") or ""
        if isinstance(raw_out, bytes):
            return raw_out.decode("utf-8", errors="replace")
        return str(raw_out)

    def _core_filemode() -> bool:
        cached = mode_cache.get("filemode")
        if isinstance(cached, bool):
            return cached
        value: bool | None = None
        raw = _run_git_text("config", "--bool", "--get", "core.filemode").strip().lower()
        if raw == "true":
            value = True
        elif raw == "false":
            value = False
        if value is None:
            value = os.name != "nt"
        mode_cache["filemode"] = value
        return value

    def _expected_git_mode(rel: str, st: os.stat_result) -> str:
        if _core_filemode():
            return "100755" if int(st.st_mode & 0o111) else "100644"
        if eff_base:
            out = _run_git_text("ls-tree", eff_base, "--", rel).strip()
            if out:
                first = out.splitlines()[0].split(None, 1)
                if first and first[0] in ("100644", "100755"):
                    return first[0]
        return "100644"

    def _record_link(rel: str, full: str, st: os.stat_result) -> None:
        if stat.S_ISLNK(st.st_mode):
            try:
                target = os.readlink(full)
            except OSError as exc:
                _handle_read_error(rel, exc)
                return
            records[rel] = ["link", target]
        else:
            records[rel] = ["reparse", int(getattr(st, "st_file_attributes", 0) & 0x400)]
        if snapshot_hashes_out is not None:
            snapshot_hashes_out[rel] = "<deleted>"
        if modes_out is not None and root_has_git:
            modes_out[rel] = "<deleted>"

    def _record_entry(rel: str, full: str) -> None:
        try:
            st = os.lstat(full)
        except OSError as exc:
            _handle_read_error(rel, exc)
            return
        if _is_link_or_reparse_stat(st):
            _record_link(rel, full, st)
            return
        if stat.S_ISDIR(st.st_mode):
            records[rel] = ["dir"]
            if from_git_candidates:
                if blob_hashes_out is not None:
                    blob_hashes_out[rel] = {"<deleted>"}
                if snapshot_hashes_out is not None:
                    snapshot_hashes_out[rel] = "<deleted>"
                if modes_out is not None and root_has_git:
                    modes_out[rel] = "<deleted>"
            return
        if stat.S_ISREG(st.st_mode):
            try:
                with open(full, "rb") as fh:
                    raw_bytes = fh.read()
            except OSError as exc:
                if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
                    _record_missing(rel)
                    return
                _raise_unavailable(rel, exc)
            file_sha = hashlib.sha256(raw_bytes).hexdigest()
            if snapshot_hashes_out is not None:
                snapshot_hashes_out[rel] = file_sha
            if blob_hashes_out is not None:
                if root_has_git:
                    git_oid: str | None = None
                    try:
                        git_oid = _git_hash_object_bytes(root, rel, raw_bytes)
                    except Exception:
                        git_oid = None
                    if not git_oid:
                        _raise_unavailable(rel, OSError("git hash-object failed"))
                    blob_hashes_out[rel] = {git_oid}
                else:
                    blob_hashes_out[rel] = {_git_blob_sha1(raw_bytes)}
            if modes_out is not None and root_has_git:
                modes_out[rel] = _expected_git_mode(rel, st)
            records[rel] = ["file", int(st.st_mode & 0o111), file_sha]
            return
        records[rel] = ["other", int(stat.S_IFMT(st.st_mode))]

    def _walk(rel_base: str, full_dir: str) -> None:
        try:
            with os.scandir(full_dir) as it:
                entries = sorted(list(it), key=lambda e: e.name)
        except OSError as exc:
            if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
                if rel_base:
                    _record_missing(rel_base)
                return
            _raise_unavailable(rel_base or ".", exc)
            return
        for entry in entries:
            name = entry.name
            if name.lower().endswith(".pyc") or name in _FP_SKIP_DIRS:
                continue
            if rel_base == "" and name == ".teamup":
                continue
            rel = f"{rel_base}/{name}" if rel_base else name
            if _is_skipped_mount(rel):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                if _is_link_or_reparse_stat(st):
                    _record_link(rel, entry.path, st)
                    continue
                if stat.S_ISDIR(st.st_mode):
                    records[rel] = ["dir"]
                    _walk(rel, entry.path)
                    continue
            except OSError as exc:
                _handle_read_error(rel, exc)
                continue
            _record_entry(rel, entry.path)

    for raw in paths or []:
        parts, _recursive, _dir_hint = _norm_parts(str(raw))
        rel = "/".join(parts)
        if not parts:
            _walk("", root)
            continue
        if _is_skipped_mount(rel):
            continue
        # Guard every ancestor prefix against symlink/NTFS reparse escape before descending.
        blocked_ancestor = False
        cur_full = root
        cur_rel = ""
        for idx, seg in enumerate(parts[:-1]):
            cur_full = os.path.join(cur_full, seg)
            cur_rel = f"{cur_rel}/{seg}" if cur_rel else seg
            try:
                anc_st = os.lstat(cur_full)
            except OSError as exc:
                _handle_read_error(rel, exc)
                blocked_ancestor = True
                break
            if _is_link_or_reparse_stat(anc_st):
                _record_link(cur_rel, cur_full, anc_st)
                records[rel] = ["ancestor_link", cur_rel]
                blocked_ancestor = True
                break
        if blocked_ancestor:
            continue
        full = os.path.join(root, *parts)
        try:
            st = os.lstat(full)
        except OSError as exc:
            _handle_read_error(rel, exc)
            continue
        if _is_link_or_reparse_stat(st):
            _record_link(rel, full, st)
            continue
        if stat.S_ISDIR(st.st_mode):
            records[rel] = ["dir"]
            if from_git_candidates:
                if blob_hashes_out is not None:
                    blob_hashes_out[rel] = {"<deleted>"}
                if snapshot_hashes_out is not None:
                    snapshot_hashes_out[rel] = "<deleted>"
                if modes_out is not None and root_has_git:
                    modes_out[rel] = "<deleted>"
                continue
            _walk(rel, full)
            continue
        # Record regular/other files even if the pattern had a trailing / or /**.
        _record_entry(rel, full)

    canonical = json.dumps(
        [[rel, records[rel]] for rel in sorted(records)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_SETTLEMENT_RETRY_MAX_INTERVAL_SEC = 30.0
_USAGE_RETRY_MAX_ATTEMPTS = 10
_MAX_PENDING_USAGE_RECORDS = 256
_FS_SAMPLE_INTERVAL_SEC = 15.0
_FS_PROGRESS_REPEAT_SEC = 60.0
_UNSET: Any = object()
_MCP_MODEL_MAX_CHARS = 96
_SQLITE_INT64_MAX = 9_223_372_036_854_775_807
_MCP_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff]")
_MCP_USAGE_INT_KEYS = frozenset((
    "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens",
))
_MCP_USAGE_ALLOWED_KEYS = _MCP_USAGE_INT_KEYS | frozenset(("input_includes_cache",))


def sanitize_mcp_model(value: Any) -> str:
    """Strictly validate and sanitize an optional MCP-reported model identifier."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise StoreError("invalid_mcp_model", "model 必须为字符串", status=400)
    if _MCP_CONTROL_RE.search(value):
        raise StoreError("invalid_mcp_model", "model 包含非法控制字符", status=400)
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) > _MCP_MODEL_MAX_CHARS:
        raise StoreError("invalid_mcp_model", f"model 长度不能超过 {_MCP_MODEL_MAX_CHARS} 个字符", status=400)
    return redact_secrets_only(cleaned)[:_MCP_MODEL_MAX_CHARS]


def parse_mcp_usage(value: Any) -> dict[str, Any] | None:
    """Strictly validate an optional MCP-reported token usage dict without coercing invalid values."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise StoreError("invalid_mcp_usage", "usage 必须为对象", status=400)
    unknown = sorted(str(k) for k in value.keys() if k not in _MCP_USAGE_ALLOWED_KEYS)
    if unknown:
        raise StoreError(
            "invalid_mcp_usage",
            f"usage 包含不支持的字段: {', '.join(unknown[:6])}",
            status=400,
        )
    out: dict[str, Any] = {}
    for key in _MCP_USAGE_INT_KEYS:
        if key not in value:
            continue
        raw = value[key]
        if type(raw) is not int or raw < 0 or raw > _SQLITE_INT64_MAX:
            raise StoreError("invalid_mcp_usage", f"usage.{key} 必须为 0..2^63-1 整数", status=400)
        out[key] = raw
    if "input_includes_cache" in value:
        raw_flag = value["input_includes_cache"]
        if type(raw_flag) is not bool:
            raise StoreError("invalid_mcp_usage", "usage.input_includes_cache 必须为布尔值", status=400)
        out["input_includes_cache"] = raw_flag
    return out or None


def pull_worker_roles() -> frozenset[str]:
    """Return roles allowed to pull cards through the desktop MCP bridge."""
    roles = set(_DEFAULT_PULL_ROLES)
    disallowed = set(_RESERVED_PULL_ROLES) | set(SUPPORTED_ROLES)
    try:
        disallowed.update(get_registry().valid_roles(include_disabled=True))
    except Exception:
        pass
    raw = str(os.environ.get("TEAMUP_MCP_PULL_ROLES") or "")
    for part in raw.split(","):
        role = part.strip().lower()
        if not role or not _PULL_ROLE_RE.fullmatch(role):
            continue
        if role in disallowed:
            continue
        roles.add(role)
    return frozenset(roles)


def pull_role_concurrency_limits(role: str) -> dict[str, int]:
    """Return canonical concurrency limits (`maxTotal`, `perProject`, `maxProjects`) for a pull role."""
    clean = str(role or "").strip().lower()
    if clean == "geminiweb":
        return {
            "maxTotal": GEMINIWEB_MAX_CONCURRENCY,
            "perProject": GEMINIWEB_PER_PROJECT_CONCURRENCY,
            "maxProjects": GEMINIWEB_MAX_PROJECTS,
        }
    return {
        "maxTotal": DEFAULT_PULL_ROLE_CONCURRENCY,
        "perProject": DEFAULT_PULL_ROLE_CONCURRENCY,
        "maxProjects": DEFAULT_PULL_ROLE_CONCURRENCY,
    }


def _utc_iso(ts: float | None) -> str | None:
    if ts is None or ts <= 0:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _json_list(raw: Any, default: list[Any] | None = None) -> list[Any]:
    if raw is None:
        return list(default or [])
    if isinstance(raw, list):
        return list(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return list(default or [])
        return parsed if isinstance(parsed, list) else list(default or [])
    return list(default or [])


def _redact_bounded(text: Any, limit: int = _SUMMARY_MAX_CHARS) -> str:
    clean = redact_secrets_only(str(text or "")).strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 3)].rstrip() + "..."


def _sanitize_verify_failure(raw: Any, *, fallback_reason: str = "") -> dict[str, Any]:
    if isinstance(raw, dict):
        out: dict[str, Any] = {}
        for key, value in raw.items():
            name = str(key)
            if name == "checkName":
                out[name] = _redact_bounded(value, 80)
            elif name == "exitCode":
                if isinstance(value, int) and not isinstance(value, bool):
                    out[name] = value
                elif value is None:
                    out[name] = None
                else:
                    out[name] = None
            elif isinstance(value, str):
                out[name] = _redact_bounded(value, 1200)
            elif isinstance(value, bool) or isinstance(value, (int, float)) or value is None:
                out[name] = value
            elif isinstance(value, list):
                out[name] = [_redact_bounded(item, 300) for item in value[:20]]
            elif isinstance(value, dict):
                out[name] = _sanitize_verify_failure(value)
            else:
                out[name] = _redact_bounded(value, 300)
        return out
    if raw is None:
        return {
            "checkName": "verify",
            "exitCode": None,
            "outputPreview": _redact_bounded(fallback_reason or "verification failed", 1200),
        }
    return {
        "checkName": "verify",
        "exitCode": None,
        "outputPreview": _redact_bounded(raw, 1200),
    }


def _finite_int(value: Any, default: int, *, code: str, label: str) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float) and not math.isfinite(value):
        raise StoreError(code, f"{label} 必须为有限数字", status=400)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(text)
        except ValueError:
            pass
        try:
            parsed = float(text)
        except ValueError:
            return default
        if not math.isfinite(parsed):
            raise StoreError(code, f"{label} 必须为有限数字", status=400)
        try:
            return int(parsed)
        except (OverflowError, ValueError) as exc:
            raise StoreError(code, f"{label} 超出数值范围", status=400) from exc
    try:
        return int(value)
    except OverflowError as exc:
        raise StoreError(code, f"{label} 超出数值范围", status=400) from exc
    except (TypeError, ValueError):
        return default


def _clamp_lease_sec(lease_sec: Any) -> int:
    value = _finite_int(lease_sec, 1800, code="invalid_lease_sec", label="leaseSec")
    return max(60, min(3600, value))


@dataclass
class McpLease:
    dispatch_id: str = ""
    role: str = ""
    card_id: str = ""
    task_ref: str = ""
    run_id: str = ""
    attempt: int = 1
    job: dict[str, Any] = field(default_factory=dict)
    handle: Any = None
    worktree_path: str = ""
    branch_name: str = ""
    artifact_type: str = "code"
    created_at: float = 0.0
    lease_expires_at: float = 0.0
    submit_attempts: int = 0
    max_submit_attempts: int = _MAX_SUBMIT_ATTEMPTS
    last_heartbeat_at: float = 0.0
    last_message: str = ""
    phase: str = "thinking"
    last_fs_sample_at: float = 0.0
    last_fs_changed_count: int = -1
    last_fs_progress_at: float = 0.0
    actual_model: str = ""
    reported_usage: dict[str, Any] | None = None
    usage_recorded: bool = False
    last_remote_policy_error: str = ""
    pending_usage_snapshot: dict[str, Any] | None = None
    pending_verify_result: dict[str, Any] | None = None
    pending_commit_result: dict[str, Any] | None = None
    submitting: bool = False
    submit_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    completed_edit_ops: dict[str, dict[str, Any]] = field(default_factory=dict)


class McpLeaseManager:
    """Thread-safe lease manager for desktop MCP pull workers."""

    def __init__(
        self,
        store: Any,
        runtime: Any,
        scheduler: Any,
        broadcaster: Any,
        data_root: Path | str,
        sandbox_mode: bool = False,
        verify_total_timeout_sec: float = _MCP_VERIFY_TOTAL_TIMEOUT_SEC,
        settlement_retry_interval_sec: float = _SETTLEMENT_RETRY_INTERVAL_SEC,
        monotonic_fn: Callable[[], float] | None = None,
        role_limits: dict[str, dict[str, int]] | None = None,
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.scheduler = scheduler
        self.broadcaster = broadcaster
        self.data_root = Path(data_root)
        self.sandbox_mode = bool(sandbox_mode)
        if verify_total_timeout_sec is None:
            self.verify_total_timeout_sec = _MCP_VERIFY_TOTAL_TIMEOUT_SEC
        else:
            self.verify_total_timeout_sec = float(verify_total_timeout_sec)
        if settlement_retry_interval_sec is None:
            self.settlement_retry_interval_sec = _SETTLEMENT_RETRY_INTERVAL_SEC
        else:
            self.settlement_retry_interval_sec = max(0.0, float(settlement_retry_interval_sec))
        self._monotonic: Callable[[], float] = monotonic_fn if callable(monotonic_fn) else time.monotonic
        self._role_limits: dict[str, dict[str, int]] = {}
        if isinstance(role_limits, dict):
            for raw_role, raw_cfg in role_limits.items():
                norm_role = self._normalize_role(raw_role)
                if not norm_role or not isinstance(raw_cfg, dict):
                    continue
                base = pull_role_concurrency_limits(norm_role)
                self._role_limits[norm_role] = {
                    key: (
                        max(1, int(raw_cfg[key]))
                        if key in raw_cfg and raw_cfg[key] is not None and not isinstance(raw_cfg[key], bool)
                        else int(base[key])
                    )
                    for key in ("maxTotal", "perProject", "maxProjects")
                }
        self._lock = threading.RLock()
        self._leases: dict[str, McpLease] = {}
        self._inflight_claims: int = 0
        self._pending_claim_verifications: dict[str, dict[str, Any]] = {}
        self._verifying_claims: set[str] = set()
        self._pending_settlements: dict[str, dict[str, Any]] = {}
        self._flushing_settlements: set[str] = set()
        self._pending_usage_records: dict[str, dict[str, Any]] = {}
        self._flushing_usage_records: set[str] = set()
        self._inflight_settlements: int = 0
        self._fs_sampler_running: bool = False
        self._stopped: bool = False
        self._watchers: dict[str, int] = {}
        self._last_seen: dict[str, float] = {}
        try:
            if getattr(scheduler, "_mcp_lease_manager", None) is None:
                scheduler._mcp_lease_manager = self
        except Exception:
            pass

    # ── Role / status helpers ────────────────────────────────────────────────

    @staticmethod
    def _normalize_role(role: Any) -> str:
        return str(role or "").strip().lower()

    def role_concurrency_limits(self, role: str) -> dict[str, int]:
        clean = self._normalize_role(role)
        custom = self._role_limits.get(clean)
        if custom is not None:
            return dict(custom)
        return pull_role_concurrency_limits(clean)

    def _require_pull_role(self, role: Any) -> str:
        clean = self._normalize_role(role)
        if clean not in pull_worker_roles():
            raise StoreError(
                "mcp_role_mismatch",
                f"角色 {clean or '(empty)'} 未启用 MCP 拉单权限",
                status=403,
                details={"role": clean, "allowedRoles": sorted(pull_worker_roles())},
            )
        return clean

    def _touch_role(self, role: str, *, ts: float | None = None) -> None:
        now = time.time() if ts is None else float(ts)
        with self._lock:
            self._last_seen[role] = now

    def active_count(self) -> int:
        with self._lock:
            return (
                len(self._leases)
                + int(self._inflight_claims or 0)
                + len(self._pending_claim_verifications)
                + len(self._pending_settlements)
                + int(self._inflight_settlements or 0)
            )

    def role_status(self, role: str) -> dict[str, Any]:
        clean = self._normalize_role(role)
        limits = self.role_concurrency_limits(clean)
        now = time.time()
        active_project_ids: set[str] = set()
        with self._lock:
            watchers = int(self._watchers.get(clean, 0) or 0)
            active_leases = 0
            for lease in self._leases.values():
                if lease.role == clean and float(lease.lease_expires_at or 0.0) > now:
                    active_leases += 1
                    job = lease.job if isinstance(lease.job, dict) else {}
                    proj = job.get("project") if isinstance(job.get("project"), dict) else {}
                    pid = str(
                        proj.get("project_id")
                        or proj.get("projectId")
                        or job.get("projectId")
                        or job.get("project_id")
                        or ""
                    ).strip()
                    if pid:
                        active_project_ids.add(pid)
            last_seen = self._last_seen.get(clean)
        connected = (
            watchers > 0
            or active_leases > 0
            or (last_seen is not None and (now - float(last_seen)) <= _ROLE_CONNECT_WINDOW_SEC)
        )
        return {
            "mcpConnected": bool(connected),
            "activeWatchers": watchers,
            "activeLeases": active_leases,
            "activeProjects": len(active_project_ids),
            "maxConcurrency": int(limits["maxTotal"]),
            "perProjectConcurrency": int(limits["perProject"]),
            "maxActiveProjects": int(limits["maxProjects"]),
            "lastSeenAt": _utc_iso(float(last_seen)) if last_seen is not None else None,
        }

    def _is_draining_or_paused(self) -> bool:
        sched = self.scheduler
        try:
            is_draining = getattr(sched, "is_draining", None)
            if callable(is_draining) and bool(is_draining()):
                return True
        except Exception:
            pass
        try:
            is_paused = getattr(sched, "is_admission_paused", None)
            if callable(is_paused) and bool(is_paused()):
                return True
        except Exception:
            pass
        return False

    def _is_scheduler_stopped(self) -> bool:
        stop_ev = getattr(self.scheduler, "_stop", None)
        if stop_ev is not None and hasattr(stop_ev, "is_set"):
            try:
                return bool(stop_ev.is_set())
            except Exception:
                return False
        return False

    def _query_dispatch_cancelled(self, dispatch_id: str) -> bool | None:
        """Tri-state cancel query: True=cancelled, False=active, None=unknown (store read failed)."""
        try:
            return bool(self.store.is_dispatch_cancelled(dispatch_id))
        except Exception:
            return None

    def _require_dispatch_cancel_state(self, lease: McpLease) -> bool:
        state = self._query_dispatch_cancelled(lease.dispatch_id)
        if state is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
        return state

    def _query_dispatch_drain_held(self, dispatch_id: str) -> bool | None:
        """Tri-state drain-hold query: True=held, False=clear, None=unknown (store read failed)."""
        checker = getattr(self.store, "is_dispatch_drain_held", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(dispatch_id))
        except Exception:
            return None

    def _guard_not_drain_held(
        self,
        lease: McpLease,
        *,
        settle_if_held: bool = False,
        usage_snapshot: Any = _UNSET,
    ) -> None:
        held = self._query_dispatch_drain_held(lease.dispatch_id)
        if held is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发排空状态，请稍后重试", status=503)
        if held is True:
            if settle_if_held:
                self._settle_drain_held(
                    lease,
                    summary="隔离验证进程或容器排空未确认，已冻结现场",
                    usage_snapshot=usage_snapshot,
                )
            raise StoreError(
                "orphan_process_drain_unverified",
                "旧执行容器或进程排空未确认，已冻结现场，禁止继续验证、修改或提交",
                status=409,
            )

    def _notify_scheduler_state(self) -> None:
        sched = self.scheduler
        cond = getattr(sched, "_drain_cond", None)
        if cond is not None:
            try:
                with cond:
                    cond.notify_all()
            except Exception:
                pass
        sync = getattr(sched, "_sync_keep_awake_from_state", None)
        if callable(sync):
            try:
                sync()
            except Exception:
                pass

    def _wake_scheduler(self) -> None:
        wake = getattr(self.scheduler, "wake", None)
        if callable(wake):
            try:
                wake()
            except Exception:
                pass

    def _broadcast_live(self) -> None:
        notify = getattr(self.broadcaster, "notify_live_progress", None)
        if callable(notify):
            try:
                notify()
            except Exception:
                pass

    def wake_waiters(self) -> None:
        """Wake long-polling wait_for_card callers on drain/stop/cancel transitions."""
        self._broadcast_live()

    # ── Card listing ─────────────────────────────────────────────────────────

    def _queued_cards(self, role: str) -> list[dict[str, Any]]:
        try:
            with self.store._read() as conn:
                rows = conn.execute(
                    "SELECT r.task_ref, r.run_id, r.project_id, r.title AS run_title, r.scope AS run_scope, "
                    "r.base_commit, r.artifact_type, r.approval_mode, "
                    "t.card_id, t.title AS card_title, t.summary AS card_summary, t.paths_json, "
                    "t.depends_on_json, t.eligible_roles_json, t.excluded_roles_json, "
                    "t.verify_commands_json, t.verify_python_path_json, t.timeout_seconds, "
                    "t.max_attempts, t.attempt "
                    "FROM tasks t JOIN runs r ON r.run_id = t.run_id "
                    "WHERE r.status = 'running' AND r.deleted = 0 AND t.status = 'queued' "
                    "ORDER BY r.created_at ASC, t.ordinal ASC"
                ).fetchall()
                try:
                    held_cards, _held_wts = self.store._collect_drain_held_sets(conn)
                except Exception:
                    held_cards = set()
                tasks_by_run: dict[str, list[Any]] = {}
                run_rows: dict[str, Any] = {}
                pending_dec_cache: dict[tuple[str, str], bool] = {}
                dec_fn = getattr(self.store, "_decisions_state_conn", None)

                def _run_tasks(run_id: str) -> list[Any]:
                    cached = tasks_by_run.get(run_id)
                    if cached is None:
                        cached = conn.execute(
                            "SELECT card_id, status, depends_on_json FROM tasks WHERE run_id = ?",
                            (run_id,),
                        ).fetchall()
                        tasks_by_run[run_id] = cached
                    return cached

                def _from_drain_held(run_id: str, card_id: str) -> bool:
                    held_in_run = {str(cid) for (rid, cid) in held_cards if str(rid) == run_id}
                    if not held_in_run:
                        return False
                    if card_id in held_in_run:
                        return True
                    run_tasks = _run_tasks(run_id)
                    affected = {card_id}
                    while True:
                        added = False
                        for tr in run_tasks:
                            tc = str(tr["card_id"])
                            if tc in affected:
                                continue
                            t_deps = [str(d) for d in _json_list(tr["depends_on_json"], [])]
                            if any(d in affected for d in t_deps):
                                affected.add(tc)
                                added = True
                        if not added:
                            break
                    affected.discard(card_id)
                    return bool(affected & held_in_run)

                def _has_pending_blocking(run_id: str, card_id: str) -> bool:
                    key = (run_id, card_id)
                    cached = pending_dec_cache.get(key)
                    if cached is not None:
                        return cached
                    result = False
                    try:
                        if run_id not in run_rows:
                            run_rows[run_id] = conn.execute(
                                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
                            ).fetchone()
                        run_row = run_rows.get(run_id)
                        if run_row is not None and callable(dec_fn):
                            pending, _confirmed = dec_fn(conn, run_row, card_id=card_id)
                            result = bool(pending)
                    except Exception:
                        result = False
                    pending_dec_cache[key] = result
                    return result

                inherits_fn = getattr(self.store, "_card_inherits_isolated_verify_conn", None)
                cards: list[dict[str, Any]] = []
                for row in rows:
                    eligible = _json_list(row["eligible_roles_json"], [])
                    excluded = _json_list(row["excluded_roles_json"], [])
                    if role not in eligible or role in excluded:
                        continue
                    run_id = str(row["run_id"] or "")
                    card_id = str(row["card_id"] or "")
                    deps = [str(d) for d in _json_list(row["depends_on_json"], [])]
                    run_tasks_list = _run_tasks(run_id)
                    status_by_id = {
                        str(tr["card_id"]): str(tr["status"]) for tr in run_tasks_list
                    }
                    if any(status_by_id.get(dep) != "passed" for dep in deps):
                        continue
                    if held_cards and _from_drain_held(run_id, card_id):
                        continue
                    if _has_pending_blocking(run_id, card_id):
                        continue
                    art_raw = row["artifact_type"] if "artifact_type" in row.keys() else "code"
                    artifact_type = normalize_artifact_type(art_raw)
                    inherited_iso = False
                    if artifact_type == "code" and callable(inherits_fn):
                        try:
                            task_by_id = {str(tr["card_id"]): tr for tr in run_tasks_list}
                            inherited_iso = bool(inherits_fn(conn, run_id, row, task_by_id=task_by_id))
                        except Exception:
                            inherited_iso = True
                    isolated_verify_required = (
                        artifact_type == "code"
                        and ((role in REMOTE_ISOLATED_VERIFY_ROLES) or inherited_iso)
                    )
                    cards.append({
                        "taskRef": str(row["task_ref"] or ""),
                        "runId": run_id,
                        "projectId": str(row["project_id"] or ""),
                        "runTitle": str(row["run_title"] or ""),
                        "runScope": str(row["run_scope"] or ""),
                        "baseCommit": str(row["base_commit"] or ""),
                        "artifactType": artifact_type,
                        "approvalMode": str(row["approval_mode"] or ""),
                        "cardId": card_id,
                        "title": str(row["card_title"] or ""),
                        "summary": str(row["card_summary"] or ""),
                        "paths": [str(p) for p in _json_list(row["paths_json"], [])],
                        "dependsOn": deps,
                        "eligibleRoles": [str(item) for item in eligible],
                        "verifyCommands": _json_list(row["verify_commands_json"], []),
                        "verifyPythonPath": [str(p) for p in _json_list(row["verify_python_path_json"], [])],
                        "timeoutSeconds": int(row["timeout_seconds"] or 1200),
                        "maxAttempts": int(row["max_attempts"] or 2),
                        "attempt": int(row["attempt"] or 0),
                        "status": "queued",
                        "isolatedVerifyRequired": isolated_verify_required,
                    })
                return cards
        except Exception:
            return self._queued_cards_fallback(role)

    @staticmethod
    def _detail_card_drain_held(
        card: dict[str, Any],
        detail: dict[str, Any],
        card_id: str,
        held_ids: set[str],
    ) -> bool:
        if card_id in held_ids:
            return True
        if card.get("drainHeld") is True:
            return True
        def _meta_is_held(m: Any) -> bool:
            return isinstance(m, dict) and (
                m.get("drainHeld") is True
                or str(m.get("state") or "") == "cleanup_pending"
                or m.get("procDrainUnverified") is True
                or m.get("identityConflict") is True
            )

        meta = card.get("procMeta")
        if _meta_is_held(meta):
            return True
        for key in ("drainHeldCardIds", "drainHeldCards"):
            val = card.get(key)
            if isinstance(val, list) and card_id in [str(x) for x in val]:
                return True
        for run in (card.get("runs") or []):
            if not isinstance(run, dict):
                continue
            if run.get("drainHeld") is True:
                return True
            rmeta = run.get("procMeta")
            if _meta_is_held(rmeta):
                return True
            if str(run.get("reasonCode") or "") == "orphan_process_drain_unverified":
                drained = (
                    isinstance(rmeta, dict)
                    and str(rmeta.get("state") or "") == "drained"
                    and not _meta_is_held(rmeta)
                )
                if not drained:
                    return True
        for key in ("drainHeld", "drainHeldCards"):
            val = detail.get(key)
            if val is True:
                return True
            if isinstance(val, list) and card_id in [str(x) for x in val]:
                return True
            if isinstance(val, dict):
                for dk, dv in val.items():
                    if str(dk) == card_id and dv:
                        return True
        return False

    @staticmethod
    def _detail_has_pending_blocking(detail: dict[str, Any], card_id: str) -> bool:
        for key in ("decisions", "pendingDecisions", "blockingDecisions"):
            items = detail.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                status = str(item.get("status") or "").lower()
                if status and status not in ("pending", "open", "unresolved", "blocking"):
                    continue
                if item.get("blocking") is False:
                    continue
                if item.get("resolved") is True or item.get("confirmed") is True:
                    continue
                cids_raw: Any = item.get("cardIds") or item.get("blocksCards") or []
                if isinstance(item.get("cardId"), str) and item.get("cardId"):
                    cids_raw = [*cids_raw, item["cardId"]] if isinstance(cids_raw, list) else [item["cardId"]]
                if isinstance(cids_raw, str):
                    cids_raw = [cids_raw]
                if isinstance(cids_raw, (list, tuple, set)):
                    cids = {str(x).strip() for x in cids_raw if str(x).strip()}
                else:
                    cids = set()
                if cids and card_id not in cids:
                    continue
                return True
        brief = detail.get("brief")
        if isinstance(brief, dict):
            pd = brief.get("pendingDecisions")
            if isinstance(pd, list) and pd:
                return True
        return False

    def _queued_cards_fallback(self, role: str) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        try:
            runs = self.store.list_runs()
        except Exception:
            return cards
        for run_summary in runs or []:
            if not isinstance(run_summary, dict):
                continue
            ref = str(run_summary.get("taskRef") or "")
            if not ref:
                continue
            try:
                detail = self.store.get_run_detail(ref)
            except Exception:
                continue
            if not isinstance(detail, dict) or detail.get("status") != "running":
                continue
            all_cards = [c for c in (detail.get("cards") or []) if isinstance(c, dict)]
            status_by_id = {
                str(c.get("cardId") or ""): str(c.get("status") or "") for c in all_cards
            }
            card_by_id = {str(c.get("cardId") or ""): c for c in all_cards}
            held_ids = {
                str(x) for x in (
                    detail.get("drainHeldCardIds")
                    or detail.get("heldCardIds")
                    or detail.get("drainHeldCards")
                    or []
                )
            }
            detail_artifact_type = normalize_artifact_type(detail.get("artifactType") or "code")

            def _fallback_inherits_isolated(card_obj: dict[str, Any], card_deps: list[str]) -> bool:
                if detail_artifact_type != "code" or not REMOTE_ISOLATED_VERIFY_ROLES:
                    return False
                if card_obj.get("isolatedVerifyRequired") is True:
                    return True
                upstream_cids: set[str] = set()
                stack_d = list(card_deps)
                while stack_d:
                    d_cid = str(stack_d.pop())
                    if d_cid in upstream_cids:
                        continue
                    upstream_cids.add(d_cid)
                    uc = card_by_id.get(d_cid)
                    if isinstance(uc, dict):
                        stack_d.extend(str(x) for x in (uc.get("dependsOn") or []))
                for u_cid in upstream_cids:
                    uc = card_by_id.get(u_cid)
                    if not isinstance(uc, dict):
                        continue
                    for r_entry in (uc.get("runs") or []):
                        if not isinstance(r_entry, dict):
                            continue
                        r_role = str(r_entry.get("role") or "").strip().lower()
                        if r_role in REMOTE_ISOLATED_VERIFY_ROLES and (
                            str(r_entry.get("status") or "") == "passed"
                            or bool(str(r_entry.get("commitSha") or "").strip())
                        ):
                            return True
                    u_assigned = str(uc.get("assignedRole") or "").strip().lower()
                    if u_assigned in REMOTE_ISOLATED_VERIFY_ROLES and (
                        str(uc.get("status") or "") == "passed"
                        or bool(str(uc.get("commitSha") or "").strip())
                    ):
                        return True
                for r_entry in (card_obj.get("runs") or []):
                    if not isinstance(r_entry, dict):
                        continue
                    r_role = str(r_entry.get("role") or "").strip().lower()
                    if r_role in REMOTE_ISOLATED_VERIFY_ROLES and (
                        bool(str(r_entry.get("commitSha") or "").strip())
                        or bool(str(r_entry.get("worktreePath") or "").strip())
                    ):
                        return True
                return False

            for card in all_cards:
                if card.get("status") != "queued":
                    continue
                card_id = str(card.get("cardId") or "")
                eligible = [str(r) for r in (card.get("eligibleRoles") or [])]
                if role not in eligible:
                    continue
                excluded = [
                    str(r).strip().lower()
                    for r in (card.get("excludedRoles") or card.get("excluded_roles") or [])
                ]
                if role in excluded:
                    continue
                deps = [str(d) for d in (card.get("dependsOn") or [])]
                if any(status_by_id.get(dep) != "passed" for dep in deps):
                    continue
                if self._detail_card_drain_held(card, detail, card_id, held_ids):
                    continue
                if self._detail_has_pending_blocking(detail, card_id):
                    continue
                isolated_verify_required = (
                    detail_artifact_type == "code"
                    and (
                        (role in REMOTE_ISOLATED_VERIFY_ROLES)
                        or _fallback_inherits_isolated(card, deps)
                    )
                )
                cards.append({
                    "taskRef": ref,
                    "runId": str(detail.get("runId") or ""),
                    "projectId": str(detail.get("projectId") or ""),
                    "runTitle": str(detail.get("title") or ""),
                    "runScope": str(detail.get("scope") or ""),
                    "baseCommit": str(detail.get("baseCommit") or ""),
                    "artifactType": detail_artifact_type,
                    "approvalMode": str(detail.get("approvalMode") or ""),
                    "cardId": card_id,
                    "title": str(card.get("title") or ""),
                    "summary": str(card.get("summary") or ""),
                    "paths": [str(p) for p in (card.get("paths") or [])],
                    "dependsOn": deps,
                    "eligibleRoles": eligible,
                    "verifyCommands": card.get("verifyCommands"),
                    "verifyCommandsKnown": ("verifyCommands" in card and card.get("verifyCommands") is not None),
                    "verifyPythonPath": card.get("verifyPythonPath") or [],
                    "timeoutSeconds": int(card.get("timeoutSeconds") or 1200),
                    "maxAttempts": int(card.get("maxAttempts") or 2),
                    "attempt": int(card.get("attempt") or 0),
                    "status": "queued",
                    "isolatedVerifyRequired": isolated_verify_required,
                })
        return cards

    @staticmethod
    def _lease_public(lease: McpLease) -> dict[str, Any]:
        return {
            "dispatchId": lease.dispatch_id,
            "taskRef": lease.task_ref,
            "cardId": lease.card_id,
            "role": lease.role,
            "attempt": int(lease.attempt),
            "artifactType": lease.artifact_type,
            "submitAttempts": int(lease.submit_attempts),
            "maxSubmitAttempts": int(lease.max_submit_attempts),
            "leaseExpiresAt": _utc_iso(lease.lease_expires_at),
            "worktreePath": lease.worktree_path,
        }

    def list_cards(self, role: str) -> dict[str, Any]:
        clean = self._require_pull_role(role)
        self._touch_role(clean)
        cards = self._queued_cards(clean)
        with self._lock:
            leases = [self._lease_public(lease) for lease in self._leases.values() if lease.role == clean]
        return {
            "ok": True,
            "role": clean,
            "cards": cards,
            "count": len(cards),
            "activeLeases": leases,
        }

    # ── Handoff / worktree helpers ───────────────────────────────────────────

    def _handoff_text(self, job: dict[str, Any]) -> str:
        ctx = getattr(self.scheduler, "_handoff_context", None)
        if not isinstance(ctx, dict):
            return ""
        key = (str(job.get("runId") or ""), str(job.get("cardId") or ""))
        raw: Any = None
        lock = getattr(self.scheduler, "_lock", None)
        try:
            if lock is not None:
                with lock:
                    raw = ctx.get(key)
            else:
                raw = ctx.get(key)
        except Exception:
            raw = None
        if not raw:
            return ""
        fmt = getattr(self.scheduler, "_format_handoff", None)
        text = ""
        if callable(fmt):
            try:
                text = str(fmt(dict(raw) if isinstance(raw, dict) else raw) or "")
            except Exception:
                text = ""
        if not text:
            if isinstance(raw, str):
                text = raw
            else:
                try:
                    text = json.dumps(raw, ensure_ascii=False, sort_keys=True)
                except (TypeError, ValueError):
                    text = str(raw)
        text = redact_secrets_only(text)
        if len(text) > _HANDOFF_MAX_CHARS:
            text = text[: max(0, _HANDOFF_MAX_CHARS - 3)].rstrip() + "..."
        return text

    def _cleanup_lease_worktree(self, lease: McpLease, *, check_drain_held: bool = True) -> bool:
        handle = lease.handle
        if handle is None:
            return True
        if check_drain_held and lease.dispatch_id and self._query_dispatch_drain_held(lease.dispatch_id) is not False:
            return False
        wt_raw = str(getattr(handle, "worktree_dir", "") or lease.worktree_path or "").strip()
        cleanup_failed = False
        detach = getattr(self.runtime, "detach_mounts", None)
        if callable(detach):
            try:
                detach(handle)
            except Exception:
                cleanup_failed = True
        cleanup = getattr(self.runtime, "cleanup_worktree", None)
        if callable(cleanup):
            try:
                cleanup(handle)
            except Exception:
                cleanup_failed = True
        if wt_raw:
            try:
                if Path(wt_raw).exists():
                    return False
            except OSError:
                return False
        return not cleanup_failed

    def _maybe_capture_handoff(
        self,
        lease: McpLease,
        *,
        reason_code: str,
        verify_failure: dict[str, Any] | None = None,
    ) -> None:
        handle = lease.handle
        if handle is None:
            return
        cap = getattr(self.scheduler, "_capture_handoff", None)
        if not callable(cap):
            return
        try:
            if hasattr(self.runtime, "has_worktree_changes") and not self.runtime.has_worktree_changes(handle):
                return
        except Exception:
            return
        job = dict(lease.job or {})
        job.setdefault("taskRef", lease.task_ref)
        job.setdefault("attempt", lease.attempt)
        job.setdefault("role", lease.role)
        job.setdefault("runId", lease.run_id)
        job.setdefault("cardId", lease.card_id)
        job.setdefault("paths", list((lease.job or {}).get("paths") or []))
        try:
            cap(job, handle, reason_code=reason_code, verify_failure=verify_failure)
        except Exception:
            pass

    def _clear_handoff(self, lease: McpLease) -> None:
        clear = getattr(self.scheduler, "_clear_handoff", None)
        if callable(clear):
            try:
                clear(lease.run_id, lease.card_id)
            except Exception:
                pass

    def _reattach_repo_map(self, handle: Any, paths: list[str]) -> None:
        if handle is None:
            return
        ensure = getattr(self.runtime, "ensure_repo_map_file", None)
        if callable(ensure):
            try:
                ensure(handle, paths)
            except Exception:
                pass

    def _write_live_progress(
        self,
        lease: McpLease,
        *,
        message: str = "",
        phase: str | None = None,
        current_action: str = "",
        notify: bool = True,
    ) -> None:
        now = time.time()
        text = _redact_bounded(message, 240)
        cur_phase = phase or lease.phase or "thinking"
        progress: dict[str, Any] = {
            "turn": int(lease.submit_attempts),
            "phase": cur_phase,
            "currentAction": _redact_bounded(current_action or text or "MCP 桌面端执行中", 240),
            "message": text,
            "elapsedSec": round(max(0.0, now - lease.created_at), 1),
            "mcpRole": lease.role,
            "submitAttempts": int(lease.submit_attempts),
            "maxSubmitAttempts": int(lease.max_submit_attempts),
            "leaseExpiresAt": _utc_iso(lease.lease_expires_at),
        }
        if lease.handle is not None:
            metrics_fn = getattr(self.runtime, "live_diff_metrics", None)
            if callable(metrics_fn):
                try:
                    metrics = metrics_fn(
                        lease.handle.worktree_dir,
                        list(getattr(lease.handle, "linked_mounts", []) or []),
                    )
                    progress["diffStats"] = {
                        "files": int(metrics.get("files", 0) or 0),
                        "insertions": int(metrics.get("insertions", 0) or 0),
                        "deletions": int(metrics.get("deletions", 0) or 0),
                    }
                    progress["changedFiles"] = int(metrics.get("files", 0) or 0)
                    progress["insertions"] = int(metrics.get("insertions", 0) or 0)
                    progress["deletions"] = int(metrics.get("deletions", 0) or 0)
                    progress["changedPaths"] = list(metrics.get("changedPaths") or [])
                except Exception:
                    pass
        updater = getattr(self.store, "update_dispatch_live_progress", None)
        if not callable(updater):
            updater = getattr(self.store, "update_live_progress", None)
        if not callable(updater):
            return
        try:
            updater(lease.dispatch_id, progress, notify=notify)
        except TypeError:
            try:
                updater(lease.dispatch_id, progress)
            except Exception:
                pass
        except Exception:
            pass

    # ── Claim ────────────────────────────────────────────────────────────────

    def _claim_card_payload(
        self,
        job: dict[str, Any],
        lease: McpLease,
        *,
        workspace_path: str,
        worktree_path: str,
        handoff: str,
    ) -> dict[str, Any]:
        card: dict[str, Any] = {
            "dispatchId": lease.dispatch_id,
            "taskRef": lease.task_ref,
            "runId": lease.run_id,
            "projectId": str(job.get("projectId") or ""),
            "runTitle": str(job.get("runTitle") or ""),
            "runScope": str(job.get("runScope") or ""),
            "cardId": lease.card_id,
            "title": str(job.get("cardTitle") or ""),
            "summary": str(job.get("cardSummary") or ""),
            "paths": [str(p) for p in (job.get("paths") or [])],
            "dependsOn": [str(d) for d in (job.get("dependsOn") or [])],
            "eligibleRoles": [str(r) for r in (job.get("eligibleRoles") or [lease.role])],
            "verifyCommands": job.get("verifyCommands") or [],
            "verifyPythonPath": [str(p) for p in (job.get("verifyPythonPath") or [])],
            "timeoutSeconds": int(job.get("timeoutSeconds") or 1200),
            "maxAttempts": int(job.get("maxAttempts") or 2),
            "attempt": int(lease.attempt),
            "role": lease.role,
            "branchName": lease.branch_name,
            "artifactType": lease.artifact_type,
            "baseCommit": str(job.get("baseCommit") or ""),
            "issueVersion": int(job.get("issueVersion") or 1),
            "confirmedDecisions": [
                dict(item) if isinstance(item, dict) else item
                for item in list(job.get("confirmedDecisions") or [])
            ],
            "reviewFeedback": str(job.get("reviewFeedback") or ""),
            "workspacePath": workspace_path,
            "worktreePath": worktree_path,
            "submitAttempt": 0,
            "maxSubmitAttempts": int(lease.max_submit_attempts),
            "leaseExpiresAt": _utc_iso(lease.lease_expires_at),
        }
        if isinstance(job.get("artifactSpec"), dict):
            card["artifactSpec"] = dict(job.get("artifactSpec") or {})
        if handoff:
            card["handoff"] = handoff
        return card

    def _next_retry_delay(self, attempts: int) -> float:
        base = max(0.0, float(self.settlement_retry_interval_sec))
        if base <= 0.0:
            return 0.0
        exp = min(max(0, int(attempts) - 1), 4)
        return min(_SETTLEMENT_RETRY_MAX_INTERVAL_SEC, base * float(1 << exp))

    def _activate_claimed_lease(
        self,
        lease: McpLease,
        job: dict[str, Any],
        *,
        workspace_path: str,
        worktree_path: str,
        handoff: str,
        lease_seconds: int,
    ) -> dict[str, Any]:
        now = time.time()
        lease.created_at = now
        lease.lease_expires_at = now + lease_seconds
        lease.last_heartbeat_at = now
        with self._lock:
            self._leases[lease.dispatch_id] = lease
            self._last_seen[lease.role] = now
        self._notify_scheduler_state()
        self._write_live_progress(lease, current_action="MCP 桌面端已领单", phase="thinking", notify=True)
        card = self._claim_card_payload(
            job,
            lease,
            workspace_path=workspace_path,
            worktree_path=worktree_path,
            handoff=handoff,
        )
        return {"ok": True, "claimed": True, "card": card}

    def _resolve_pending_claim_for_role(self, role: str, *, lease_seconds: int) -> dict[str, Any] | None:
        """Resolve any pending claim verification owned by *role* before claiming a new card."""
        while True:
            with self._lock:
                candidates = [
                    did for did, entry in self._pending_claim_verifications.items()
                    if entry.get("role") == role and did not in self._verifying_claims
                ]
                in_progress = any(
                    entry.get("role") == role and did in self._verifying_claims
                    for did, entry in self._pending_claim_verifications.items()
                )
            if not candidates:
                if in_progress:
                    limits = self.role_concurrency_limits(role)
                    max_total = max(1, int(limits["maxTotal"]))
                    with self._lock:
                        unsettled_role_leases = sum(1 for l in self._leases.values() if l.role == role)
                        role_pending_claims = sum(
                            1 for e in self._pending_claim_verifications.values()
                            if e.get("role") == role
                        )
                    if (unsettled_role_leases + role_pending_claims) >= max_total:
                        raise StoreError("mcp_state_unavailable", "待核实领单正在确认状态，请稍后重试", status=503)
                    return None
                return None
            did = candidates[0]
            with self._lock:
                entry = self._pending_claim_verifications.get(did)
                if entry is None or did in self._verifying_claims:
                    continue
                self._verifying_claims.add(did)
                self._inflight_settlements = int(self._inflight_settlements or 0) + 1
            try:
                cancel_state = self._query_dispatch_cancelled(did)
                if cancel_state is None:
                    with self._lock:
                        cur = self._pending_claim_verifications.get(did)
                        if cur is not None:
                            cur["attempts"] = int(cur.get("attempts") or 0) + 1
                            cur["next_retry_at"] = self._monotonic() + self._next_retry_delay(cur["attempts"])
                    raise StoreError("mcp_state_unavailable", "暂无法确认待交付卡片的取消状态，请稍后重试", status=503)
                with self._lock:
                    popped = self._pending_claim_verifications.pop(did, None)
                if popped is None:
                    continue
                lease = popped["lease"]
                if cancel_state is True:
                    self._settle_cancelled(lease)
                    continue
                if time.time() >= float(popped.get("expires_at") or 0.0):
                    self._requeue_undelivered_claim(
                        lease, summary="未交付待核实领单已过期，已原子撤回队列",
                    )
                    continue
                if self._is_draining_or_paused():
                    with self._lock:
                        self._pending_claim_verifications[did] = popped
                    raise StoreError(
                        "draining_or_paused",
                        "守护进程正在排空换版或准入暂停，暂不接受新的 MCP 领单",
                        status=409,
                    )
                popped_job = popped["job"]
                if (
                    normalize_artifact_type(popped_job.get("artifactType") or "code") == "code"
                    and self._requires_isolated_verify(role, popped_job)
                ):
                    iso_ok, iso_reason = self._check_isolated_verify_ready(
                        _json_list(popped_job.get("verifyCommands"), [])
                    )
                    if not iso_ok:
                        self._requeue_undelivered_claim(
                            lease,
                            summary=f"Docker 隔离验证运行时不可用，待核实代码卡已撤回队列: {iso_reason}",
                        )
                        return {
                            "ok": False,
                            "claimed": False,
                            "code": "isolated_verify_unavailable",
                            "error": f"远端 code 卡需要可用的 Docker 隔离验证运行时: {iso_reason}",
                        }
                return self._activate_claimed_lease(
                    lease,
                    popped_job,
                    workspace_path=str(popped.get("workspace_path") or ""),
                    worktree_path=str(popped.get("worktree_path") or ""),
                    handoff=str(popped.get("handoff") or ""),
                    lease_seconds=lease_seconds,
                )
            finally:
                with self._lock:
                    self._verifying_claims.discard(did)
                    self._inflight_settlements = max(0, int(self._inflight_settlements or 0) - 1)
                self._notify_scheduler_state()

    def claim_next(
        self,
        role: str,
        *,
        lease_sec: int = 1800,
    ) -> dict[str, Any]:
        clean = self._require_pull_role(role)
        lease_seconds = _clamp_lease_sec(lease_sec)
        if self.sandbox_mode:
            raise StoreError(
                "sandbox_read_only",
                "当前处于只读沙箱预览模式（TEAMUP_SANDBOX=1），已禁止 MCP 领单与写操作",
                status=403,
            )
        if self._is_draining_or_paused():
            raise StoreError(
                "draining_or_paused",
                "守护进程正在排空换版或准入暂停，暂不接受新的 MCP 领单",
                status=409,
            )
        self._touch_role(clean)
        resolved = self._resolve_pending_claim_for_role(clean, lease_seconds=lease_seconds)
        if resolved is not None:
            return resolved
        sched = self.scheduler
        sched_lock = getattr(sched, "_lock", None)
        reserved = {"yes": False}

        @contextmanager
        def _claim_fence():
            def _check() -> bool:
                if bool(getattr(sched, "_draining", False)):
                    return False
                if bool(getattr(sched, "_admission_paused", False)):
                    return False
                stop_ev = getattr(sched, "_stop", None)
                if stop_ev is not None and hasattr(stop_ev, "is_set") and stop_ev.is_set():
                    return False
                with self._lock:
                    self._inflight_claims += 1
                reserved["yes"] = True
                return True

            if sched_lock is not None:
                with sched_lock:
                    ok = _check()
            else:
                with self._lock:
                    ok = _check()
            yield ok

        try:
            limits = self.role_concurrency_limits(clean)
            inherited_cache = _WAIT_PROBE_CACHE.get()
            probe_cache: dict[tuple[str, ...], tuple[bool, str]] = (
                dict(inherited_cache) if inherited_cache is not None else {}
            )

            # Pre-probe ONLY claimable ready candidates in queue order BEFORE entering
            # store._tx() so blocking subprocesses never hold TeamUpStore._lock
            # or SQLite BEGIN IMMEDIATE. Stop early on first candidate with
            # nonIsolatedRoles or probed-ok isolated image tuple.
            list_ready_fn = getattr(self.store, "list_claimable_ready_candidates", None)
            if callable(list_ready_fn):
                ready_cands = list_ready_fn(
                    available_roles={clean},
                    per_role_concurrency=int(limits["maxTotal"]),
                    max_concurrency=(
                        None
                        if clean in REMOTE_ISOLATED_VERIFY_ROLES
                        else int(getattr(self.scheduler, "max_concurrency", 12) or 12)
                    ),
                    per_project_concurrency=(
                        int(limits["perProject"]) if clean in REMOTE_ISOLATED_VERIFY_ROLES else None
                    ),
                    max_active_projects=(
                        int(limits["maxProjects"]) if clean in REMOTE_ISOLATED_VERIFY_ROLES else None
                    ),
                    exclude_global_cap_roles=(
                        None if clean in REMOTE_ISOLATED_VERIFY_ROLES else REMOTE_ISOLATED_VERIFY_ROLES
                    ),
                )
            else:
                ready_cands = []
            for cand in ready_cands:
                if cand.get("nonIsolatedRoles"):
                    break
                if not cand.get("isolatedRoles"):
                    continue
                if normalize_artifact_type(cand.get("artifactType") or "code") != "code":
                    break
                cmds = _json_list(cand.get("verifyCommands"), [])
                try:
                    img_key = tuple(required_docker_verify_images(cmds))
                except ValueError:
                    continue
                cached_probe = probe_cache.get(img_key)
                if cached_probe is None:
                    cached_probe = self._check_isolated_verify_ready(cmds)
                    probe_cache[img_key] = cached_probe
                if cached_probe[0]:
                    break

            def _isolated_verify_filter(run_row: Any, task_row: Any) -> bool:
                run_atype = normalize_artifact_type(
                    run_row["artifact_type"] if "artifact_type" in run_row.keys() else "code"
                )
                if run_atype != "code":
                    return True
                cmds = _json_list(task_row["verify_commands_json"], [])
                try:
                    img_key = tuple(required_docker_verify_images(cmds))
                except ValueError:
                    return False
                cached = probe_cache.get(img_key)
                if cached is None:
                    return False
                return bool(cached[0])

            if clean in REMOTE_ISOLATED_VERIFY_ROLES:
                claim_kwargs: dict[str, Any] = {
                    "available_roles": {clean},
                    "role_priority": lambda _r: (0.0, 0),
                    "incarnation_id": str(getattr(self.scheduler, "incarnation_id", "") or ""),
                    "tx_fence": _claim_fence,
                    "per_role_concurrency": int(limits["maxTotal"]),
                    "max_concurrency": None,
                    "per_project_concurrency": int(limits["perProject"]),
                    "max_active_projects": int(limits["maxProjects"]),
                    "isolated_verify_filter": _isolated_verify_filter,
                }
            else:
                claim_kwargs = {
                    "available_roles": {clean},
                    "role_priority": lambda _r: (0.0, 0),
                    "incarnation_id": str(getattr(self.scheduler, "incarnation_id", "") or ""),
                    "tx_fence": _claim_fence,
                    "per_role_concurrency": int(limits["maxTotal"]),
                    "max_concurrency": int(getattr(self.scheduler, "max_concurrency", 12) or 12),
                    "exclude_global_cap_roles": REMOTE_ISOLATED_VERIFY_ROLES,
                    "isolated_verify_filter": _isolated_verify_filter,
                }
            job = self.store.claim_next_dispatch(**claim_kwargs)
            if not job:
                return {"ok": True, "claimed": False, "card": None}
            if (
                normalize_artifact_type(job.get("artifactType") or "code") == "code"
                and self._requires_isolated_verify(clean, job)
            ):
                job_cmds = _json_list(job.get("verifyCommands"), [])
                cached_job_probe: tuple[bool, str] | None = None
                try:
                    cached_job_probe = probe_cache.get(tuple(required_docker_verify_images(job_cmds)))
                except ValueError as exc:
                    cached_job_probe = (False, str(exc))
                iso_ready, iso_reason = (
                    cached_job_probe
                    if cached_job_probe is not None
                    else self._check_isolated_verify_ready(job_cmds)
                )
                if not iso_ready:
                    did_refuse = str(job.get("dispatchId") or "")
                    self._requeue_undelivered_claim(
                        McpLease(
                            dispatch_id=did_refuse,
                            role=clean,
                            card_id=str(job.get("cardId") or ""),
                            task_ref=str(job.get("taskRef") or ""),
                            run_id=str(job.get("runId") or ""),
                        ),
                        summary=f"Docker 隔离验证运行时不可用，已拒绝领取需隔离的代码卡: {iso_reason}",
                    )
                    return {
                        "ok": False,
                        "claimed": False,
                        "code": "isolated_verify_unavailable",
                        "error": f"code 卡需要可用的 Docker 隔离验证运行时: {iso_reason}",
                    }

            dispatch_id = str(job.get("dispatchId") or "")
            task_ref = str(job.get("taskRef") or "")
            card_id = str(job.get("cardId") or "")
            attempt = int(job.get("attempt") or 1)
            paths = [str(p) for p in (job.get("paths") or [])]
            artifact_type = normalize_artifact_type(job.get("artifactType") or "code")
            handle: Any = None
            worktree_path = ""
            workspace_path = str((job.get("project") or {}).get("workspace_path") or "")

            if artifact_type == "code":
                repo_path = Path(workspace_path)
                try:
                    base_commit = str(job.get("baseCommit") or "") or self.runtime.resolve_head_commit(repo_path)
                    worktree_dir = (
                        self.data_root / "worktrees" / task_ref / card_id / f"a{attempt}-{dispatch_id[-6:]}"
                    )
                    shared_dirs = (job.get("project") or {}).get("readonlyMounts") or []
                    handle = self.runtime.prepare_worktree(
                        repo_path=repo_path,
                        base_commit=base_commit,
                        worktree_dir=worktree_dir,
                        branch_name=str(job.get("branchName") or ""),
                        shared_dirs=shared_dirs,
                        upstream_commits=job.get("upstreamCommits") or [],
                    )
                    if (job.get("verifyCommands") and self._requires_isolated_verify(clean, job)
                            and getattr(self.runtime, "name", "") == "local_worktree"):
                        from .docker_verify import capture_checkout_pin

                        try:
                            handle.checkout_pin = capture_checkout_pin(
                                handle.worktree_dir, handle.effective_base or base_commit,
                            )
                        except OSError:
                            self._requeue_undelivered_claim(
                                McpLease(dispatch_id=dispatch_id, role=clean, card_id=card_id,
                                         task_ref=task_ref, run_id=str(job.get("runId") or ""),
                                         handle=handle, worktree_path=str(handle.worktree_dir)),
                                summary="无法冻结隔离验测基线，未交付代码卡已退回",
                            )
                            return {"ok": False, "claimed": False, "code": "isolated_verify_unavailable",
                                    "error": "无法冻结隔离验测基线"}
                    ensure = getattr(self.runtime, "ensure_repo_map_file", None)
                    if callable(ensure):
                        try:
                            ensure(handle, paths)
                        except Exception:
                            pass
                    worktree_path = str(handle.worktree_dir)
                    workspace_path = worktree_path
                except Exception as exc:
                    if handle is not None:
                        self._cleanup_lease_worktree(
                            McpLease(dispatch_id=dispatch_id, role=clean, handle=handle)
                        )
                    err_text = _redact_bounded(str(exc) or "worktree_prepare_failed", 400)
                    settled_fail = self._persist_settlement(
                        dispatch_id,
                        passed=False,
                        reason_code="worktree_prepare_failed",
                        summary=err_text,
                    )
                    self._notify_scheduler_state()
                    if settled_fail is not None:
                        self._wake_scheduler()
                    return {
                        "ok": False,
                        "claimed": False,
                        "code": "worktree_prepare_failed",
                        "error": err_text,
                    }
                try:
                    self.store.mark_dispatch_runtime(
                        dispatch_id, worktree_path=worktree_path, status="running",
                    )
                except Exception as exc:
                    err_text = _redact_bounded(str(exc) or "mcp_state_unavailable", 400)
                    undelivered_lease = McpLease(
                        dispatch_id=dispatch_id,
                        role=clean,
                        card_id=card_id,
                        task_ref=task_ref,
                        run_id=str(job.get("runId") or ""),
                        handle=handle,
                        worktree_path=worktree_path,
                    )
                    self._requeue_undelivered_claim(
                        undelivered_lease,
                        summary=f"运行登记异常，未交付代码卡已原子撤回队列: {err_text}",
                    )
                    return {
                        "ok": False,
                        "claimed": False,
                        "code": "mcp_state_unavailable",
                        "error": err_text,
                    }
            else:
                try:
                    self.store.mark_dispatch_runtime(dispatch_id, worktree_path="", status="running")
                except Exception as exc:
                    err_text = _redact_bounded(str(exc), 400)
                    settled_fail = self._persist_settlement(
                        dispatch_id,
                        passed=False,
                        reason_code="mcp_undelivered_requeued",
                        summary=err_text,
                        undelivered_requeue=True,
                    )
                    self._notify_scheduler_state()
                    if settled_fail is not None:
                        self._wake_scheduler()
                    return {"ok": False, "claimed": False, "code": "headless_cli_failed", "error": err_text}

            handoff = self._handoff_text(job)
            now = time.time()
            lease = McpLease(
                dispatch_id=dispatch_id,
                role=clean,
                card_id=card_id,
                task_ref=task_ref,
                run_id=str(job.get("runId") or ""),
                attempt=attempt,
                job=dict(job),
                handle=handle,
                worktree_path=worktree_path,
                branch_name=str(job.get("branchName") or ""),
                artifact_type=artifact_type,
                created_at=now,
                lease_expires_at=now + lease_seconds,
                submit_attempts=0,
                max_submit_attempts=_MAX_SUBMIT_ATTEMPTS,
                last_heartbeat_at=now,
                last_message="",
                phase="thinking",
            )
            cancel_state = self._query_dispatch_cancelled(dispatch_id)
            if cancel_state is True:
                self._settle_cancelled(lease)
                return {"ok": True, "claimed": False, "card": None}
            if cancel_state is None:
                with self._lock:
                    self._pending_claim_verifications[dispatch_id] = {
                        "role": clean,
                        "lease": lease,
                        "job": dict(job),
                        "workspace_path": workspace_path,
                        "worktree_path": worktree_path,
                        "handoff": handoff,
                        "expires_at": now + lease_seconds,
                        "attempts": 1,
                        "next_retry_at": self._monotonic() + self._next_retry_delay(1),
                    }
                self._notify_scheduler_state()
                raise StoreError("mcp_state_unavailable", "暂无法确认卡片取消状态，已暂停交付，请稍后重试", status=503)

            return self._activate_claimed_lease(
                lease,
                job,
                workspace_path=workspace_path,
                worktree_path=worktree_path,
                handoff=handoff,
                lease_seconds=lease_seconds,
            )
        finally:
            if reserved["yes"]:
                with self._lock:
                    if self._inflight_claims > 0:
                        self._inflight_claims -= 1
                self._notify_scheduler_state()

    # ── Long-poll wait ───────────────────────────────────────────────────────

    def _wait_after(self, seq: int, tick: int, timeout: float) -> tuple[int, int]:
        waiter = getattr(self.broadcaster, "wait_after", None)
        if not callable(waiter):
            time.sleep(min(max(0.0, timeout), 0.2))
            return seq, tick
        try:
            result = waiter(seq, tick, timeout=timeout)
        except TypeError:
            result = waiter(seq, timeout=timeout)
        try:
            new_seq, new_tick = result
            return int(new_seq), int(new_tick)
        except (TypeError, ValueError):
            return seq, tick

    def _role_active_accounting(self, role: str) -> tuple[int, dict[str, int]]:
        """Return (total_active, project_active_counts) matching store.py without double-counting SQL and memory."""
        seen_dids: set[str] = set()
        total = 0
        counts: dict[str, int] = {}
        read_fn = getattr(self.store, "_read", None)
        if callable(read_fn):
            try:
                held_pred_fn = getattr(self.store, "_drain_held_sql_predicate", None)
                is_held_fn = getattr(self.store, "_is_dispatch_drain_held", None)
                held_pred = held_pred_fn("d.") if callable(held_pred_fn) else "0"
                with read_fn() as conn:
                    rows = conn.execute(
                        "SELECT d.dispatch_id, r.project_id, d.status, d.reason_code, d.proc_meta_json, d.pid, d.pgid "
                        "FROM dispatches d JOIN runs r ON r.run_id = d.run_id "
                        "WHERE d.role = ? "
                        "  AND (d.status IN ('running','verifying') "
                        f"   OR (d.status IN ('cancelled','failed') AND {held_pred}))",
                        (role,),
                    ).fetchall()
                sql_seen: set[str] = set()
                sql_total = 0
                sql_counts: dict[str, int] = {}
                for row in rows:
                    did = str(row["dispatch_id"])
                    if did in sql_seen:
                        continue
                    if row["status"] in ("cancelled", "failed") and (
                        not callable(is_held_fn) or not is_held_fn(row)
                    ):
                        continue
                    sql_seen.add(did)
                    sql_total += 1
                    pid = str(row["project_id"] or "")
                    if pid:
                        sql_counts[pid] = sql_counts.get(pid, 0) + 1
                seen_dids.update(sql_seen)
                total += sql_total
                for pid, cnt in sql_counts.items():
                    counts[pid] = counts.get(pid, 0) + cnt
            except Exception:
                pass
        with self._lock:
            for lease in self._leases.values():
                if lease.role != role or lease.dispatch_id in seen_dids:
                    continue
                seen_dids.add(lease.dispatch_id)
                total += 1
                job = lease.job if isinstance(lease.job, dict) else {}
                proj = job.get("project") if isinstance(job.get("project"), dict) else {}
                pid = str(proj.get("project_id") or job.get("projectId") or "")
                if pid:
                    counts[pid] = counts.get(pid, 0) + 1
            for did, entry in self._pending_claim_verifications.items():
                if entry.get("role") != role or did in seen_dids:
                    continue
                seen_dids.add(did)
                total += 1
                job = entry.get("job") if isinstance(entry.get("job"), dict) else {}
                proj = job.get("project") if isinstance(job.get("project"), dict) else {}
                pid = str(proj.get("project_id") or job.get("projectId") or "")
                if pid:
                    counts[pid] = counts.get(pid, 0) + 1
        return total, counts

    def _role_project_active_counts(self, role: str) -> dict[str, int]:
        return self._role_active_accounting(role)[1]

    def _filter_claimable_cards(
        self,
        role: str,
        cards: list[dict[str, Any]],
        limits: dict[str, int],
    ) -> list[dict[str, Any]]:
        if not cards:
            return cards
        max_total = max(1, int(limits["maxTotal"]))
        total_active, proj_counts = self._role_active_accounting(role)
        if total_active >= max_total:
            return []
        if role not in REMOTE_ISOLATED_VERIFY_ROLES:
            return cards
        per_proj = max(1, int(limits["perProject"]))
        max_projs = max(1, int(limits["maxProjects"]))
        active_projs = {p for p, c in proj_counts.items() if c > 0}
        out: list[dict[str, Any]] = []
        for card in cards:
            pid = str(card.get("projectId") or "")
            if proj_counts.get(pid, 0) >= per_proj:
                continue
            if pid not in active_projs and len(active_projs) >= max_projs:
                continue
            out.append(card)
        return out

    def wait_for_card(
        self,
        role: str,
        *,
        timeout_sec: int = 300,
        auto_claim: bool = True,
    ) -> dict[str, Any]:
        clean = self._require_pull_role(role)
        timeout = _finite_int(timeout_sec, 300, code="invalid_timeout_sec", label="timeoutSec")
        timeout = max(0, min(300, timeout))
        self._touch_role(clean)
        with self._lock:
            self._watchers[clean] = int(self._watchers.get(clean, 0) or 0) + 1
        try:
            deadline = time.monotonic() + float(timeout)
            seq = int(getattr(self.broadcaster, "_seq", 0) or 0)
            tick = int(getattr(self.broadcaster, "_live_tick", 0) or 0)
            first_pass = True
            wait_probe_cache: dict[tuple[str, ...], tuple[bool, str]] = {}
            wait_probe_cache_ts: float = 0.0
            wait_probe_ttl_sec = 2.0
            while True:
                self._touch_role(clean)
                if self._is_scheduler_stopped():
                    return {
                        "ok": True,
                        "claimed": False,
                        "timeout": False,
                        "stopped": True,
                        "role": clean,
                    }
                if self._is_draining_or_paused():
                    return {
                        "ok": True,
                        "claimed": False,
                        "timeout": False,
                        "draining": True,
                        "role": clean,
                    }
                remaining = deadline - time.monotonic()
                if not first_pass and remaining <= 0:
                    return {"ok": True, "claimed": False, "timeout": True, "role": clean}
                first_pass = False
                limits = self.role_concurrency_limits(clean)
                max_total = max(1, int(limits["maxTotal"]))
                with self._lock:
                    active_lease_count = sum(
                        1 for lease in self._leases.values()
                        if lease.role == clean
                    )
                    pending_claim_count = sum(
                        1 for entry in self._pending_claim_verifications.values()
                        if entry.get("role") == clean
                    )
                if auto_claim and pending_claim_count > 0 and active_lease_count < max_total:
                    try:
                        res = self.claim_next(clean)
                    except StoreError as exc:
                        if exc.code == "draining_or_paused":
                            return {
                                "ok": True,
                                "claimed": False,
                                "timeout": False,
                                "draining": True,
                                "role": clean,
                            }
                        raise
                    if isinstance(res, dict) and res.get("ok") is False:
                        return res
                    if isinstance(res, dict) and res.get("claimed"):
                        return res
                if (active_lease_count + pending_claim_count) < max_total:
                    cards = self._filter_claimable_cards(clean, self._queued_cards(clean), limits)
                    if cards:
                        if auto_claim:
                            now_probe = time.monotonic()
                            if wait_probe_cache and (now_probe - wait_probe_cache_ts) >= wait_probe_ttl_sec:
                                wait_probe_cache.clear()
                            any_card_ready = False
                            for cand_card in cards:
                                if not cand_card.get("isolatedVerifyRequired"):
                                    any_card_ready = True
                                    break
                                raw_cand_cmds = cand_card.get("verifyCommands")
                                if raw_cand_cmds is None:
                                    matched_cmds: Any = None
                                    list_ready_fn = getattr(self.store, "list_claimable_ready_candidates", None)
                                    if callable(list_ready_fn):
                                        try:
                                            auth_cands = list_ready_fn(
                                                available_roles={clean},
                                                per_project_concurrency=int(limits["perProject"]),
                                                max_active_projects=int(limits["maxProjects"]),
                                            )
                                        except Exception:
                                            auth_cands = []
                                        target_key = (str(cand_card.get("runId") or ""), str(cand_card.get("cardId") or ""))
                                        for auth_cand in auth_cands or []:
                                            if (
                                                isinstance(auth_cand, dict)
                                                and (str(auth_cand.get("runId") or ""), str(auth_cand.get("cardId") or "")) == target_key
                                            ):
                                                matched_cmds = auth_cand.get("verifyCommands")
                                                break
                                    if matched_cmds is None:
                                        any_card_ready = True
                                        break
                                    cand_cmds = _json_list(matched_cmds, [])
                                else:
                                    cand_cmds = _json_list(raw_cand_cmds, [])
                                try:
                                    img_key = tuple(required_docker_verify_images(cand_cmds))
                                except ValueError:
                                    continue
                                cached_probe = wait_probe_cache.get(img_key)
                                if cached_probe is None:
                                    if not wait_probe_cache:
                                        wait_probe_cache_ts = time.monotonic()
                                    cached_probe = self._check_isolated_verify_ready(cand_cmds)
                                    wait_probe_cache[img_key] = cached_probe
                                if cached_probe[0]:
                                    any_card_ready = True
                                    break
                            if not any_card_ready:
                                wait_timeout = min(2.0, max(0.0, deadline - time.monotonic()))
                                if timeout == 0 or wait_timeout <= 0:
                                    return {"ok": True, "claimed": False, "timeout": True, "role": clean}
                                seq, tick = self._wait_after(seq, tick, wait_timeout)
                                continue
                        if not auto_claim:
                            return {
                                "ok": True,
                                "claimed": False,
                                "available": True,
                                "card": cards[0],
                                "cards": cards,
                                "role": clean,
                            }
                        try:
                            cache_token = _WAIT_PROBE_CACHE.set(wait_probe_cache)
                            try:
                                res = self.claim_next(clean)
                            finally:
                                _WAIT_PROBE_CACHE.reset(cache_token)
                        except StoreError as exc:
                            if exc.code == "draining_or_paused":
                                return {
                                    "ok": True,
                                    "claimed": False,
                                    "timeout": False,
                                    "draining": True,
                                    "role": clean,
                                }
                            raise
                        if isinstance(res, dict) and res.get("ok") is False:
                            return res
                        if isinstance(res, dict) and res.get("claimed"):
                            return res
                wait_timeout = min(5.0, max(0.0, deadline - time.monotonic()))
                if timeout == 0 or wait_timeout <= 0:
                    return {"ok": True, "claimed": False, "timeout": True, "role": clean}
                seq, tick = self._wait_after(seq, tick, wait_timeout)
        finally:
            with self._lock:
                cur = int(self._watchers.get(clean, 1) or 1)
                if cur <= 1:
                    self._watchers.pop(clean, None)
                else:
                    self._watchers[clean] = cur - 1
            self._touch_role(clean)

    # ── Lease lookup / lifecycle ─────────────────────────────────────────────

    def _require_lease(self, dispatch_id: str, role: str) -> McpLease:
        clean = self._require_pull_role(role)
        did = str(dispatch_id or "").strip()
        with self._lock:
            lease = self._leases.get(did)
        if lease is None:
            raise StoreError(
                "mcp_lease_not_found",
                f"未找到 MCP 领单租约: {did or '(empty)'}",
                status=404,
                details={"dispatchId": did},
            )
        if lease.role != clean:
            raise StoreError(
                "mcp_role_mismatch",
                f"租约归属角色 {lease.role} 与当前角色 {clean} 不一致，无权操作",
                status=403,
                details={"dispatchId": did, "leaseRole": lease.role, "role": clean},
            )
        return lease

    def _drop_lease(self, lease: McpLease) -> bool:
        with self._lock:
            current = self._leases.get(lease.dispatch_id)
            if current is not lease:
                return False
            self._leases.pop(lease.dispatch_id, None)
        self._broadcast_live()
        self._notify_scheduler_state()
        return True

    def _extend_lease(self, lease: McpLease, extend_sec: int) -> float:
        now = time.time()
        delta = max(0, min(
            int(_LEASE_EXTEND_CAP_SEC),
            _finite_int(extend_sec, 600, code="invalid_extend_sec", label="extendSec"),
        ))
        with self._lock:
            base_created = lease.created_at if lease.created_at > 0 else now
            cap = base_created + _LEASE_EXTEND_CAP_SEC
            lease.lease_expires_at = min(cap, max(float(lease.lease_expires_at), now + delta))
            lease.last_heartbeat_at = now
            return lease.lease_expires_at

    def _mark_status(self, lease: McpLease, status: str) -> None:
        try:
            self.store.mark_dispatch_runtime(lease.dispatch_id, status=status)
        except Exception:
            pass

    @staticmethod
    def _inspect_settled_dispatch(
        settled: Any,
        dispatch_id: str,
        *,
        expected_commit_sha: str = "",
    ) -> tuple[str, dict[str, Any] | None]:
        """Inspect authoritative settlement state for *dispatch_id* from finish_dispatch detail."""
        if not isinstance(settled, dict):
            return "unknown", None
        target = str(dispatch_id or "").strip()
        if not target:
            return "unknown", None
        found: dict[str, Any] | None = None
        for card in settled.get("cards") or []:
            if not isinstance(card, dict):
                continue
            for run_entry in card.get("runs") or []:
                if isinstance(run_entry, dict) and str(run_entry.get("dispatchId") or "") == target:
                    found = run_entry
                    break
            if found is not None:
                break
        if found is None:
            if str(settled.get("status") or "").lower() == "cancelled":
                return "cancelled", None
            return "unknown", None
        disp_status = str(found.get("status") or "").lower()
        if disp_status == "cancelled":
            return "cancelled", found
        if disp_status == "passed":
            if expected_commit_sha:
                actual_sha = str(found.get("commitSha") or "")
                if actual_sha != str(expected_commit_sha):
                    return "failed", found
            return "accepted", found
        if disp_status == "failed":
            return "failed", found
        return "unknown", found

    @staticmethod
    def _build_usage_snapshot(
        lease: McpLease | None,
        *,
        call_id: str | None = None,
        model: str | None = None,
        reported_usage: Any = _UNSET,
    ) -> dict[str, Any] | None:
        if lease is None:
            return None
        job = lease.job if isinstance(lease.job, dict) else {}
        project_id = str(job.get("projectId") or "")
        task_ref = str(lease.task_ref or job.get("taskRef") or "")
        if not project_id or not task_ref:
            return None
        eff_call_id = (
            str(call_id).strip()
            if call_id is not None and str(call_id).strip()
            else f"mcp:submit-{max(1, int(lease.submit_attempts or 0) + 1)}"
        )
        eff_model = lease.actual_model if model is None else str(model)
        raw_usage = lease.reported_usage if reported_usage is _UNSET else reported_usage
        return {
            "project_id": project_id,
            "task_ref": task_ref,
            "dispatch_id": lease.dispatch_id,
            "attempt": int(lease.attempt or 1),
            "call_id": eff_call_id,
            "role": lease.role,
            "model": eff_model,
            "purpose": "discuss" if lease.artifact_type in ("consult", "research") else "implement",
            "reported_usage": dict(raw_usage) if isinstance(raw_usage, dict) else None,
        }

    @staticmethod
    def _usage_queue_key(snapshot: dict[str, Any]) -> str:
        return f"{snapshot.get('dispatch_id', '')}:{snapshot.get('call_id', '')}"

    def _enqueue_pending_usage(self, snapshot: dict[str, Any]) -> str:
        key = self._usage_queue_key(snapshot)
        delay = self._next_retry_delay(1)
        with self._lock:
            self._pending_usage_records[key] = {
                "snapshot": dict(snapshot),
                "attempts": 1,
                "next_retry_at": self._monotonic() + delay,
            }
            while len(self._pending_usage_records) > _MAX_PENDING_USAGE_RECORDS:
                oldest_key = next(iter(self._pending_usage_records))
                if oldest_key == key and len(self._pending_usage_records) == 1:
                    break
                self._pending_usage_records.pop(oldest_key, None)
        return key

    def _record_or_enqueue_usage(self, snapshot: dict[str, Any] | None) -> tuple[bool, str | None]:
        if not isinstance(snapshot, dict):
            return True, None
        key = self._usage_queue_key(snapshot)
        if self._record_mcp_usage_snapshot(snapshot):
            with self._lock:
                self._pending_usage_records.pop(key, None)
            return True, None
        return False, self._enqueue_pending_usage(snapshot)

    def _record_retry_attempt_usage(
        self,
        lease: McpLease,
        usage_snapshot: dict[str, Any] | None,
    ) -> None:
        if isinstance(usage_snapshot, dict) and usage_snapshot.get("reported_usage") is not None:
            self._record_or_enqueue_usage(usage_snapshot)
        with self._lock:
            lease.actual_model = ""
            lease.reported_usage = None

    def _record_mcp_usage_snapshot(self, snapshot: dict[str, Any] | None) -> bool:
        if not isinstance(snapshot, dict):
            return True
        rec_fn = getattr(self.store, "record_usage_call", None)
        if not callable(rec_fn):
            return True
        u = snapshot.get("reported_usage") if isinstance(snapshot.get("reported_usage"), dict) else None
        input_tokens: int | None = None
        cache_read: int | None = None
        cache_write: int | None = None
        output_tokens: int | None = None
        input_includes_cache: bool | None = None
        source = "unknown"
        precision = "unknown"
        unknown_reason = "usage_not_reported_by_mcp"
        if u is not None:
            raw_in = u.get("input_tokens")
            raw_cr = u.get("cache_read_tokens")
            raw_cw = u.get("cache_write_tokens")
            output_tokens = u.get("output_tokens")
            incl = u.get("input_includes_cache")
            if raw_in is not None and raw_cr is not None and incl is not None:
                if incl is True:
                    if raw_cr + (raw_cw or 0) > raw_in:
                        unknown_reason = "invalid_usage_bounds"
                    else:
                        input_tokens = raw_in
                        cache_read = raw_cr
                        cache_write = raw_cw
                        input_includes_cache = True
                        source = "api_receipt"
                        precision = "exact"
                        unknown_reason = ""
                else:
                    total_in = raw_in + raw_cr + (raw_cw or 0)
                    if total_in > _SQLITE_INT64_MAX:
                        unknown_reason = "invalid_usage_bounds"
                    else:
                        input_tokens = total_in
                        cache_read = raw_cr
                        cache_write = raw_cw
                        input_includes_cache = False
                        source = "api_receipt"
                        precision = "exact"
                        unknown_reason = ""
            elif raw_in is not None and raw_cr is None:
                input_tokens = raw_in
                cache_write = raw_cw
                input_includes_cache = incl
                unknown_reason = "cache_read_not_reported"
            else:
                cache_write = raw_cw
                input_includes_cache = incl
                unknown_reason = "ambiguous_cache_accounting"
        try:
            rec_fn(
                project_id=snapshot["project_id"],
                task_ref=snapshot["task_ref"],
                dispatch_id=snapshot["dispatch_id"],
                attempt=snapshot["attempt"],
                turn=1,
                call_id=snapshot["call_id"],
                role=snapshot["role"],
                model=snapshot["model"],
                purpose=snapshot["purpose"],
                input_tokens=input_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                output_tokens=output_tokens,
                input_includes_cache=input_includes_cache,
                is_cumulative=False,
                granularity="call",
                source=source,
                precision=precision,
                unknown_reason=unknown_reason,
            )
            return True
        except Exception:
            return False

    def _record_mcp_usage_once(self, lease: McpLease | None) -> None:
        if lease is None:
            return
        with self._lock:
            if lease.usage_recorded:
                return
            snap = self._build_usage_snapshot(lease)
        if self._record_mcp_usage_snapshot(snap):
            with self._lock:
                lease.usage_recorded = True

    def _sample_active_code_leases(self) -> int:
        """Throttled non-blocking git status progress sampler executed outside `_lock` and `submit_lock`."""
        now_mono = self._monotonic()
        now_wall = time.time()
        with self._lock:
            if self._stopped:
                return 0
            candidates = [
                (lease, str(getattr(lease.handle, "worktree_dir", "") or lease.worktree_path or "").strip())
                for lease in self._leases.values()
                if lease.artifact_type == "code"
                and not lease.submitting
                and float(lease.lease_expires_at or 0.0) > now_wall
                and (lease.last_fs_sample_at <= 0.0 or (now_mono - lease.last_fs_sample_at) >= _FS_SAMPLE_INTERVAL_SEC)
            ]
        sampled = 0
        git_env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
        for lease, wt_str in candidates:
            if not wt_str:
                continue
            wt_path = Path(wt_str)
            if not wt_path.is_dir():
                continue
            with self._lock:
                if (
                    self._stopped
                    or self._leases.get(lease.dispatch_id) is not lease
                    or lease.submitting
                    or time.time() >= float(lease.lease_expires_at or 0.0)
                ):
                    continue
            try:
                proc = subprocess.run(
                    [
                        "git", "--no-optional-locks", "-c", "core.quotepath=false",
                        "status", "--porcelain", "-z", "--untracked-files=all",
                    ],
                    cwd=str(wt_path),
                    stdin=subprocess.DEVNULL,
                    env=git_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=2.0,
                    check=False,
                    **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
                )
            except Exception:
                with self._lock:
                    if not self._stopped and self._leases.get(lease.dispatch_id) is lease and not lease.submitting:
                        lease.last_fs_sample_at = self._monotonic()
                continue
            if proc.returncode != 0:
                with self._lock:
                    if not self._stopped and self._leases.get(lease.dispatch_id) is lease and not lease.submitting:
                        lease.last_fs_sample_at = self._monotonic()
                continue
            count = 0
            parts = (proc.stdout or "").split("\x00")
            idx = 0
            while idx < len(parts):
                entry = parts[idx]
                idx += 1
                if len(entry) < 4:
                    continue
                xy = entry[:2]
                rel = entry[3:].replace("\\", "/")
                if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
                    idx += 1  # Skip NUL-separated source path for renames/copies.
                if not rel or rel == ".teamup/repo-map.md" or rel == ".teamup/" or rel.startswith(".teamup/"):
                    continue
                count += 1
            now_after = self._monotonic()
            should_push = False
            phase = "thinking"
            with self._lock:
                if (
                    self._stopped
                    or self._leases.get(lease.dispatch_id) is not lease
                    or lease.submitting
                    or time.time() >= float(lease.lease_expires_at or 0.0)
                ):
                    continue
                lease.last_fs_sample_at = now_after
                prev = lease.last_fs_changed_count
                lease.last_fs_changed_count = count
                if count != prev and (count > 0 or prev > 0):
                    should_push = True
                elif count > 0 and (now_after - lease.last_fs_progress_at) >= _FS_PROGRESS_REPEAT_SEC:
                    should_push = True
                if should_push:
                    lease.last_fs_progress_at = now_after
                    phase = "editing" if count > 0 else (lease.phase or "thinking")
            sampled += 1
            if should_push:
                if self._query_dispatch_cancelled(lease.dispatch_id) is not False:
                    continue
                with self._lock:
                    if (
                        self._stopped
                        or self._leases.get(lease.dispatch_id) is not lease
                        or lease.submitting
                        or time.time() >= float(lease.lease_expires_at or 0.0)
                    ):
                        continue
                action = f"MCP 桌面端修改中（已变更 {count} 个文件）" if count > 0 else "MCP 桌面端执行中"
                try:
                    self._write_live_progress(
                        lease,
                        phase=phase,
                        current_action=action,
                        message=action,
                        notify=True,
                    )
                except Exception:
                    pass
        return sampled

    def _trigger_async_code_lease_sampling(self) -> bool:
        """Spawn at most one bounded daemon thread to sample active code leases without blocking callers."""
        now_mono = self._monotonic()
        now_wall = time.time()
        with self._lock:
            if self._stopped or self._fs_sampler_running:
                return False
            has_due = any(
                lease.artifact_type == "code"
                and not lease.submitting
                and float(lease.lease_expires_at or 0.0) > now_wall
                and (lease.last_fs_sample_at <= 0.0 or (now_mono - lease.last_fs_sample_at) >= _FS_SAMPLE_INTERVAL_SEC)
                for lease in self._leases.values()
            )
            if not has_due:
                return False
            self._fs_sampler_running = True

        def _runner() -> None:
            try:
                self._sample_active_code_leases()
            except Exception:
                pass
            finally:
                with self._lock:
                    self._fs_sampler_running = False

        thread = threading.Thread(target=_runner, name="teamup-mcp-fs-sampler", daemon=True)
        try:
            thread.start()
            return True
        except Exception:
            with self._lock:
                self._fs_sampler_running = False
            return False

    def _call_finish_dispatch(self, dispatch_id: str, fin_kw: dict[str, Any]) -> dict[str, Any]:
        return self.scheduler._finish_dispatch(dispatch_id, **fin_kw)

    def _persist_settlement(
        self,
        dispatch_id: str,
        *,
        passed: bool,
        reason_code: str = "",
        summary: str = "",
        commit_sha: str = "",
        actual_model: str = "",
        delivery: dict[str, Any] | None = None,
        verify_failure: dict[str, Any] | None = None,
        auto_accept_turbo: bool = False,
        undelivered_requeue: bool = False,
        lease: McpLease | None = None,
        clear_handoff: bool = False,
        cleanup_worktree: bool = True,
        usage_snapshot: Any = _UNSET,
        proc_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Persist terminal state; retain a rate-limited durable retry entry + drain placeholder on store failure."""
        if undelivered_requeue:
            usage_snap = None
        elif usage_snapshot is _UNSET:
            if lease is not None and isinstance(lease.pending_usage_snapshot, dict):
                usage_snap = dict(lease.pending_usage_snapshot)
            else:
                usage_snap = self._build_usage_snapshot(lease)
        else:
            usage_snap = dict(usage_snapshot) if isinstance(usage_snapshot, dict) else None
        frozen: dict[str, Any] = {
            "passed": bool(passed),
            "reason_code": str(reason_code or ""),
            "commit_sha": str(commit_sha or ""),
            "actual_model": str(actual_model or ""),
            "summary": str(summary or ""),
            "delivery": dict(delivery) if isinstance(delivery, dict) else None,
            "verify_failure": dict(verify_failure) if isinstance(verify_failure, dict) else None,
            "auto_accept_turbo": bool(auto_accept_turbo),
            "undelivered_requeue": bool(undelivered_requeue),
            "retained_worktree_path": "",
            "cleanup_after_settlement_handle": (
                lease.handle
                if (lease is not None and bool(auto_accept_turbo) and not cleanup_worktree and lease.handle is not None)
                else None
            ),
            "proc_meta": dict(proc_meta) if isinstance(proc_meta, dict) and proc_meta else None,
            "usage_snapshot": usage_snap,
            "usage_recorded": False,
            "attempts": 0,
            "next_retry_at": 0.0,
        }
        with self._lock:
            if lease is not None:
                lease.pending_verify_result = None
                lease.pending_commit_result = None
                lease.pending_usage_snapshot = None
            self._pending_settlements[dispatch_id] = frozen
            self._flushing_settlements.add(dispatch_id)
            self._inflight_settlements = int(self._inflight_settlements or 0) + 1
        settled: dict[str, Any] | None = None
        made_progress = False
        try:
            if lease is not None:
                trusted_wt = str(
                    getattr(lease.handle, "worktree_dir", "") or lease.worktree_path or ""
                ).strip()
                cleaned_wt = True
                if cleanup_worktree:
                    drain_now = self._query_dispatch_drain_held(dispatch_id)
                    if drain_now is False:
                        cleaned_wt = self._cleanup_lease_worktree(lease)
                    else:
                        cleaned_wt = False
                if frozen["undelivered_requeue"]:
                    retained_wt = "" if cleaned_wt else trusted_wt
                    frozen["retained_worktree_path"] = retained_wt
                    with self._lock:
                        cur = self._pending_settlements.get(dispatch_id)
                        if cur is not None:
                            cur["retained_worktree_path"] = retained_wt
                if clear_handoff:
                    self._clear_handoff(lease)
                self._drop_lease(lease)
            try:
                if frozen["undelivered_requeue"]:
                    settled = self.store.requeue_undelivered_dispatch(
                        dispatch_id,
                        summary=frozen["summary"],
                        worktree_path=frozen["retained_worktree_path"],
                    )
                else:
                    fin_kw: dict[str, Any] = {
                        "passed": frozen["passed"],
                        "reason_code": frozen["reason_code"],
                        "commit_sha": frozen["commit_sha"],
                        "actual_model": frozen["actual_model"],
                        "summary": frozen["summary"],
                        "delivery": frozen["delivery"],
                        "verify_failure": frozen["verify_failure"],
                    }
                    if frozen.get("proc_meta"):
                        fin_kw["proc_meta"] = frozen["proc_meta"]
                    settled = self._call_finish_dispatch(dispatch_id, fin_kw)
            except Exception:
                settled = None
                with self._lock:
                    cur = self._pending_settlements.get(dispatch_id)
                    if cur is not None:
                        cur["attempts"] = int(cur.get("attempts") or 0) + 1
                        cur["next_retry_at"] = self._monotonic() + self._next_retry_delay(cur["attempts"])
            else:
                made_progress = True
                if not frozen["undelivered_requeue"] and frozen.get("usage_snapshot") is not None:
                    ok_usage, _ = self._record_or_enqueue_usage(frozen["usage_snapshot"])
                    if ok_usage:
                        frozen["usage_recorded"] = True
                        if lease is not None:
                            with self._lock:
                                lease.usage_recorded = True
                with self._lock:
                    self._pending_settlements.pop(dispatch_id, None)
                if (
                    frozen["auto_accept_turbo"]
                    and isinstance(settled, dict)
                    and settled.get("status") != "accepted"
                ):
                    outcome, _ = self._inspect_settled_dispatch(
                        settled, dispatch_id, expected_commit_sha=frozen["commit_sha"],
                    )
                    if outcome == "accepted":
                        auto = getattr(self.scheduler, "_maybe_auto_accept_turbo", None)
                        if callable(auto):
                            try:
                                auto(settled, dispatch_id=dispatch_id)
                            except Exception:
                                pass
            return settled
        finally:
            with self._lock:
                self._flushing_settlements.discard(dispatch_id)
                self._inflight_settlements = max(0, int(self._inflight_settlements or 0) - 1)
            self._notify_scheduler_state()
            if made_progress:
                self._wake_scheduler()

    def flush_pending_usage_records(self, *, skip_keys: set[str] | None = None) -> int:
        """Idempotently retry due usage-only writes without re-running settlement, cleanup, or turbo gates."""
        now_mono = self._monotonic()
        excluded = set(skip_keys or ())
        with self._lock:
            due_keys = [
                key for key, entry in self._pending_usage_records.items()
                if key not in self._flushing_usage_records
                and key not in excluded
                and now_mono >= float(entry.get("next_retry_at") or 0.0)
            ]
        flushed = 0
        for key in due_keys:
            now_mono = self._monotonic()
            with self._lock:
                entry = self._pending_usage_records.get(key)
                if (
                    entry is None
                    or key in self._flushing_usage_records
                    or now_mono < float(entry.get("next_retry_at") or 0.0)
                ):
                    continue
                self._flushing_usage_records.add(key)
                snap = dict(entry.get("snapshot") or {})
            ok = False
            try:
                ok = self._record_mcp_usage_snapshot(snap)
            finally:
                with self._lock:
                    self._flushing_usage_records.discard(key)
                    cur = self._pending_usage_records.get(key)
                    if ok:
                        self._pending_usage_records.pop(key, None)
                        flushed += 1
                    elif cur is not None:
                        attempts = int(cur.get("attempts") or 0) + 1
                        if attempts >= _USAGE_RETRY_MAX_ATTEMPTS:
                            self._pending_usage_records.pop(key, None)
                        else:
                            cur["attempts"] = attempts
                            cur["next_retry_at"] = self._monotonic() + self._next_retry_delay(attempts)
        return flushed

    def flush_pending_settlements(self) -> int:
        """Idempotently retry due pending terminal settlements and decoupled usage-only records."""
        now_mono = self._monotonic()
        with self._lock:
            pending_ids = [
                did for did, entry in self._pending_settlements.items()
                if did not in self._flushing_settlements
                and now_mono >= float(entry.get("next_retry_at") or 0.0)
            ]
        flushed = 0
        newly_enqueued_usage_keys: set[str] = set()
        for dispatch_id in pending_ids:
            now_mono = self._monotonic()
            with self._lock:
                entry = self._pending_settlements.get(dispatch_id)
                if (
                    entry is None
                    or dispatch_id in self._flushing_settlements
                    or now_mono < float(entry.get("next_retry_at") or 0.0)
                ):
                    continue
                self._flushing_settlements.add(dispatch_id)
                self._inflight_settlements = int(self._inflight_settlements or 0) + 1
                frozen = dict(entry)
            made_progress = False
            try:
                try:
                    if frozen.get("undelivered_requeue"):
                        settled = self.store.requeue_undelivered_dispatch(
                            dispatch_id,
                            summary=str(frozen.get("summary") or ""),
                            worktree_path=str(frozen.get("retained_worktree_path") or ""),
                        )
                    else:
                        fin_kw = {
                            "passed": frozen.get("passed"),
                            "reason_code": frozen.get("reason_code", ""),
                            "commit_sha": frozen.get("commit_sha", ""),
                            "actual_model": frozen.get("actual_model", ""),
                            "summary": frozen.get("summary", ""),
                            "delivery": frozen.get("delivery"),
                            "verify_failure": frozen.get("verify_failure"),
                        }
                        if frozen.get("proc_meta"):
                            fin_kw["proc_meta"] = frozen["proc_meta"]
                        settled = self._call_finish_dispatch(dispatch_id, fin_kw)
                except Exception:
                    with self._lock:
                        cur = self._pending_settlements.get(dispatch_id)
                        if cur is not None:
                            cur["attempts"] = int(cur.get("attempts") or 0) + 1
                            cur["next_retry_at"] = self._monotonic() + self._next_retry_delay(cur["attempts"])
                    continue
                made_progress = True
                if (
                    not frozen.get("undelivered_requeue")
                    and not frozen.get("usage_recorded")
                    and frozen.get("usage_snapshot") is not None
                ):
                    ok_usage, enq_key = self._record_or_enqueue_usage(frozen.get("usage_snapshot"))
                    if not ok_usage and enq_key:
                        newly_enqueued_usage_keys.add(enq_key)
                with self._lock:
                    self._pending_settlements.pop(dispatch_id, None)
                if (
                    frozen.get("auto_accept_turbo")
                    and isinstance(settled, dict)
                ):
                    outcome, _ = self._inspect_settled_dispatch(
                        settled, dispatch_id, expected_commit_sha=str(frozen.get("commit_sha") or ""),
                    )
                    if outcome in ("accepted", "cancelled"):
                        pending_handle = frozen.get("cleanup_after_settlement_handle")
                        if pending_handle is not None and self._query_dispatch_drain_held(dispatch_id) is False:
                            try:
                                tmp_lease = McpLease(dispatch_id=dispatch_id, handle=pending_handle)
                                self._cleanup_lease_worktree(tmp_lease)
                            except Exception:
                                pass
                    if outcome == "accepted" and settled.get("status") != "accepted":
                        auto = getattr(self.scheduler, "_maybe_auto_accept_turbo", None)
                        if callable(auto):
                            try:
                                auto(settled, dispatch_id=dispatch_id)
                            except Exception:
                                pass
                flushed += 1
            finally:
                with self._lock:
                    self._flushing_settlements.discard(dispatch_id)
                    self._inflight_settlements = max(0, int(self._inflight_settlements or 0) - 1)
                if made_progress:
                    self._notify_scheduler_state()
                    self._wake_scheduler()
        flushed += self.flush_pending_usage_records(skip_keys=newly_enqueued_usage_keys)
        return flushed

    def _requeue_undelivered_claim(
        self,
        lease: McpLease,
        *,
        summary: str = "未交付待核实领单已原子撤回队列",
    ) -> dict[str, Any] | None:
        return self._persist_settlement(
            lease.dispatch_id,
            passed=False,
            reason_code="mcp_undelivered_requeued",
            summary=_redact_bounded(summary, _SUMMARY_MAX_CHARS),
            undelivered_requeue=True,
            lease=lease,
            clear_handoff=False,
            cleanup_worktree=True,
        )

    def _settle_cancelled(self, lease: McpLease, *, usage_snapshot: Any = _UNSET) -> dict[str, Any]:
        self._persist_settlement(
            lease.dispatch_id,
            passed=False,
            reason_code="task_cancelled",
            summary="MCP 桌面端卡片已取消",
            lease=lease,
            clear_handoff=True,
            cleanup_worktree=True,
            usage_snapshot=usage_snapshot,
        )
        return {"ok": False, "code": "dispatch_cancelled", "cancelled": True}

    def _settle_failure(
        self,
        lease: McpLease,
        *,
        reason_code: str,
        summary: str,
        verify_failure: dict[str, Any] | None = None,
        capture_handoff: bool = True,
        clear_handoff: bool = False,
        cleanup_worktree: bool = True,
        usage_snapshot: Any = _UNSET,
    ) -> dict[str, Any] | None:
        rc = redact_secrets_only(str(reason_code or "").strip())[:120] or "headless_cli_failed"
        summary_text = _redact_bounded(summary or rc, _SUMMARY_MAX_CHARS)
        if capture_handoff:
            self._maybe_capture_handoff(lease, reason_code=rc, verify_failure=verify_failure)
        return self._persist_settlement(
            lease.dispatch_id,
            passed=False,
            reason_code=rc,
            actual_model=lease.actual_model,
            summary=summary_text,
            verify_failure=verify_failure,
            lease=lease,
            clear_handoff=clear_handoff,
            cleanup_worktree=cleanup_worktree,
            usage_snapshot=usage_snapshot,
        )

    def _settle_expired(self, lease: McpLease, *, usage_snapshot: Any = _UNSET) -> dict[str, Any] | None:
        return self._settle_failure(
            lease,
            reason_code="headless_timed_out",
            summary="MCP 租约超时未续约，已回收隔离工作树",
            capture_handoff=True,
            usage_snapshot=usage_snapshot,
        )

    def _settle_drain_held(
        self,
        lease: McpLease,
        *,
        summary: str,
        verify_failure: dict[str, Any] | None = None,
        usage_snapshot: Any = _UNSET,
        proc_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        return self._persist_settlement(
            lease.dispatch_id,
            passed=False,
            reason_code="orphan_process_drain_unverified",
            actual_model=lease.actual_model,
            summary=_redact_bounded(summary or "隔离验证进程或容器排空未确认，已冻结现场", _SUMMARY_MAX_CHARS),
            verify_failure=verify_failure,
            lease=lease,
            clear_handoff=False,
            cleanup_worktree=False,
            usage_snapshot=usage_snapshot,
            proc_meta=proc_meta,
        )

    def _finish_success(
        self,
        lease: McpLease,
        *,
        summary: str,
        commit_sha: str,
        delivery: dict[str, Any],
        usage_snapshot: Any = _UNSET,
    ) -> dict[str, Any] | None:
        return self._persist_settlement(
            lease.dispatch_id,
            passed=True,
            reason_code="completed",
            commit_sha=commit_sha,
            actual_model=lease.actual_model,
            summary=summary,
            delivery=delivery,
            auto_accept_turbo=True,
            lease=lease,
            clear_handoff=True,
            cleanup_worktree=False,
            usage_snapshot=usage_snapshot,
        )

    # ── Heartbeat ────────────────────────────────────────────────────────────

    def heartbeat(
        self,
        dispatch_id: str,
        *,
        role: str,
        message: str = "",
        extend_sec: int = 600,
    ) -> dict[str, Any]:
        lease = self._require_lease(dispatch_id, role)
        self._guard_not_drain_held(lease, settle_if_held=False)
        cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
        if cancel_state is True:
            acquired = lease.submit_lock.acquire(blocking=False)
            if acquired:
                try:
                    with self._lock:
                        still_current = self._leases.get(lease.dispatch_id) is lease
                    if still_current:
                        return self._settle_cancelled(lease)
                finally:
                    lease.submit_lock.release()
            return {"ok": False, "code": "dispatch_cancelled", "cancelled": True}
        if cancel_state is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
        text = _redact_bounded(message, 240)
        delta = max(0, min(
            int(_LEASE_EXTEND_CAP_SEC),
            _finite_int(extend_sec, 600, code="invalid_extend_sec", label="extendSec"),
        ))
        expired_now = False
        with self._lock:
            if self._leases.get(lease.dispatch_id) is not lease:
                raise StoreError(
                    "mcp_lease_not_found",
                    f"未找到 MCP 领单租约: {lease.dispatch_id}",
                    status=404,
                )
            now = time.time()
            if now >= float(lease.lease_expires_at or 0.0):
                expired_now = True
            else:
                base_created = lease.created_at if lease.created_at > 0 else now
                cap = base_created + _LEASE_EXTEND_CAP_SEC
                lease.lease_expires_at = min(cap, max(float(lease.lease_expires_at), now + max(0, delta)))
                lease.last_heartbeat_at = now
                lease.last_message = text
                self._last_seen[lease.role] = now
                expires_at = lease.lease_expires_at
                submit_attempt = lease.submit_attempts
                max_submit = lease.max_submit_attempts
        if expired_now:
            acquired = lease.submit_lock.acquire(blocking=False)
            if acquired:
                try:
                    with self._lock:
                        still_expired = (
                            self._leases.get(lease.dispatch_id) is lease
                            and time.time() >= float(lease.lease_expires_at or 0.0)
                        )
                    if still_expired:
                        held_exp = self._query_dispatch_drain_held(lease.dispatch_id)
                        if held_exp is True:
                            self._settle_drain_held(lease, summary="隔离验证进程或容器排空未确认，已冻结现场")
                            raise StoreError(
                                "orphan_process_drain_unverified",
                                "旧执行容器或进程排空未确认，已冻结现场，禁止回收工作树",
                                status=409,
                            )
                        if held_exp is None:
                            raise StoreError(
                                "mcp_state_unavailable",
                                "暂无法读取派发排空状态，请稍后重试",
                                status=503,
                            )
                        self._settle_expired(lease)
                finally:
                    lease.submit_lock.release()
            raise StoreError("mcp_lease_expired", "MCP 领单租约已过期", status=409)
        self._write_live_progress(
            lease,
            message=text,
            phase=lease.phase or "thinking",
            current_action=text or "MCP 桌面端执行中",
            notify=True,
        )
        return {
            "ok": True,
            "cancelled": False,
            "dispatchId": lease.dispatch_id,
            "role": lease.role,
            "leaseExpiresAt": _utc_iso(expires_at),
            "submitAttempt": submit_attempt,
            "maxSubmitAttempts": max_submit,
            "message": text,
        }

    # ── Submit (Option A in-place hot self-repair) ───────────────────────────

    @staticmethod
    def _sanitize_scope_mismatch_details(raw_details: Any, *, max_items: int = 20) -> list[dict[str, str]]:
        if not isinstance(raw_details, (list, tuple)):
            return []
        cleaned: list[dict[str, str]] = []
        for det in raw_details[:max(1, int(max_items))]:
            if not isinstance(det, dict):
                continue
            rel = redact_secrets_only(str(det.get("path") or "").strip())
            if not rel:
                continue
            kind = str(det.get("changeKind") or "content_changed").strip() or "content_changed"
            stage = "verify" if str(det.get("stage") or "").strip().lower() == "verify" else "worker"
            cleaned.append({
                "path": rel,
                "changeKind": kind,
                "stage": stage,
            })
        return cleaned

    @classmethod
    def _resolve_scope_mismatch_details(
        cls,
        scope_res: Any,
        *,
        handle: Any = None,
        default_stage: str = "worker",
    ) -> list[dict[str, str]]:
        out_paths = [str(p) for p in (getattr(scope_res, "out_of_scope_paths", None) or []) if str(p).strip()]
        raw_details = getattr(scope_res, "out_of_scope_details", None) or []
        if not raw_details and out_paths and handle is not None:
            wt = getattr(handle, "worktree_dir", None)
            if wt is not None:
                eff_base = str(getattr(handle, "effective_base", "") or getattr(handle, "base_commit", "") or "")
                computed: list[dict[str, Any]] = []
                for p in out_paths[:20]:
                    try:
                        computed.append(
                            classify_out_of_scope_path(Path(wt), eff_base, p, stage=default_stage)
                        )
                    except Exception:
                        computed.append({"path": p, "changeKind": "content_changed", "stage": default_stage})
                raw_details = computed
        return cls._sanitize_scope_mismatch_details(raw_details)

    @staticmethod
    def _scope_conclusion(scope_res: Any, out_of_scope_details: list[dict[str, str]] | None = None) -> str:
        out_paths = [
            redact_secrets_only(str(p))
            for p in (getattr(scope_res, "out_of_scope_paths", None) or [])
            if str(p)
        ]
        reason_code = str(getattr(scope_res, "reason_code", "") or "headless_write_scope_mismatch")
        details = out_of_scope_details if out_of_scope_details is not None else (getattr(scope_res, "out_of_scope_details", None) or [])
        if out_paths:
            summary = format_scope_mismatch_summary(out_paths, details)
            return extract_first_line_conclusion(
                f"改动超出批准路径（{summary}）；请撤回越界改动并在批准 paths 内重新提交",
                max_chars=300,
            )
        if reason_code == "headless_no_project_changes":
            return "未检测到有效代码改动；请在批准路径内完成修改后重新提交"
        return extract_first_line_conclusion(
            f"写域校验未通过（{reason_code}）；请仅在批准路径内修改后重新提交",
            max_chars=240,
        )

    @staticmethod
    def _verify_conclusion(reason_code: str, verify_failure: dict[str, Any] | None) -> str:
        fail = verify_failure if isinstance(verify_failure, dict) else {}
        check = str(fail.get("checkName") or "verify")
        exit_code = fail.get("exitCode")
        preview = str(fail.get("outputPreview") or "")
        first = extract_first_line_conclusion(preview, max_chars=180)
        base = f"验收命令 {check} 未通过"
        if exit_code is not None:
            base += f" (exitCode={exit_code})"
        if first:
            base += f"：{first}"
        elif reason_code:
            base += f"：{reason_code}"
        return extract_first_line_conclusion(base, max_chars=240)

    @staticmethod
    def _retry_in_place_response(
        *,
        submit_attempt: int,
        max_submit_attempts: int,
        reason_code: str,
        conclusion: str,
        out_of_scope_paths: list[str] | None = None,
        scope_mismatch_details: list[dict[str, str]] | None = None,
        verify_failure: dict[str, Any] | None = None,
        worktree_path: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": True,
            "accepted": False,
            "retryInPlace": True,
            "settled": False,
            "submitAttempt": int(submit_attempt),
            "maxSubmitAttempts": int(max_submit_attempts),
            "remainingSubmits": max(0, int(max_submit_attempts) - int(submit_attempt)),
            "reasonCode": str(reason_code or ""),
            "conclusion": str(conclusion or "")[:300],
            "outOfScopePaths": [redact_secrets_only(str(p)) for p in (out_of_scope_paths or [])],
            "worktreePath": str(worktree_path or ""),
        }
        if scope_mismatch_details:
            payload["scopeMismatchDetails"] = list(scope_mismatch_details)
        if verify_failure is not None:
            payload["verifyFailure"] = verify_failure
        return payload

    @staticmethod
    def _settled_failure_response(
        *,
        submit_attempt: int,
        max_submit_attempts: int,
        reason_code: str,
        conclusion: str,
        out_of_scope_paths: list[str] | None = None,
        scope_mismatch_details: list[dict[str, str]] | None = None,
        verify_failure: dict[str, Any] | None = None,
        settled: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": True,
            "accepted": False,
            "retryInPlace": False,
            "settled": bool(settled),
            "submitAttempt": int(submit_attempt),
            "maxSubmitAttempts": int(max_submit_attempts),
            "remainingSubmits": max(0, int(max_submit_attempts) - int(submit_attempt)),
            "reasonCode": str(reason_code or ""),
            "conclusion": str(conclusion or "")[:300],
            "outOfScopePaths": [redact_secrets_only(str(p)) for p in (out_of_scope_paths or [])],
        }
        if scope_mismatch_details:
            payload["scopeMismatchDetails"] = list(scope_mismatch_details)
        if not settled:
            payload["settlementPending"] = True
        if verify_failure is not None:
            payload["verifyFailure"] = verify_failure
        return payload

    def _requires_isolated_verify(self, role: str, job: dict[str, Any] | None = None) -> bool:
        return (
            str(role or "").strip().lower() in REMOTE_ISOLATED_VERIFY_ROLES
            or bool((job or {}).get("isolatedVerifyRequired"))
        )

    def _check_isolated_verify_ready(self, commands: list[Any] | tuple[Any, ...] | None = None) -> tuple[bool, str]:
        checker = getattr(self.runtime, "is_isolated_verify_ready", None)
        return call_isolated_verify_checker(checker, commands)

    def _require_isolated_verify_ready(self, commands: list[Any] | tuple[Any, ...] | None = None) -> None:
        ok, reason = self._check_isolated_verify_ready(commands)
        if not ok:
            raise StoreError(
                "isolated_verify_unavailable",
                f"远端代码执行需要可用的 Docker 隔离验证运行时: {reason}",
                status=503,
            )

    def _settle_expired_if_eligible(
        self,
        lease: McpLease,
        *,
        reason: str,
        usage_snapshot: Any = _UNSET,
    ) -> None:
        """Expire a lease only after confirming it is neither drain-held nor cancelled."""
        self._guard_not_drain_held(lease, settle_if_held=True, usage_snapshot=usage_snapshot)
        cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
        if cancel_state is True:
            raise StoreError("dispatch_cancelled", "任务已取消，已中止验证", status=409)
        if cancel_state is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
        self._settle_expired(lease, usage_snapshot=usage_snapshot)
        raise StoreError("mcp_lease_expired", reason, status=409)

    def _prepare_verify_lease_budget(
        self,
        lease: McpLease,
        *,
        extend: bool = True,
        usage_snapshot: Any = _UNSET,
    ) -> float:
        """Reserve bounded lease headroom before blocking verification; never revive expired leases.

        When `extend=False`, re-validates lease identity/expiry/cap and recomputes the remaining
        verification budget without extending `lease_expires_at` (used right before `_run_verify`
        after potentially blocking status/progress writes).
        """
        self._guard_not_drain_held(lease, settle_if_held=True, usage_snapshot=usage_snapshot)
        cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
        if cancel_state is True:
            raise StoreError("dispatch_cancelled", "任务已取消，已中止验证", status=409)
        if cancel_state is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，已中止验证", status=503)
        requested = max(0.0, float(self.verify_total_timeout_sec))
        retry_headroom = min(60.0, max(1.0, requested * 0.25))
        expired = False
        effective_timeout = requested
        with self._lock:
            now = time.time()
            if self._leases.get(lease.dispatch_id) is not lease:
                raise StoreError(
                    "mcp_lease_not_found",
                    f"未找到 MCP 领单租约: {lease.dispatch_id}",
                    status=404,
                )
            cur_exp = float(lease.lease_expires_at or 0.0)
            base_created = lease.created_at if lease.created_at > 0 else now
            cap = base_created + _LEASE_EXTEND_CAP_SEC
            if now >= cur_exp or now >= cap:
                expired = True
            else:
                next_exp = (
                    min(cap, max(cur_exp, now + requested + retry_headroom))
                    if extend
                    else min(cap, cur_exp)
                )
                rem_lease = next_exp - now
                if rem_lease >= requested + retry_headroom:
                    effective_timeout = requested
                else:
                    effective_timeout = max(
                        0.0,
                        min(requested, rem_lease - min(retry_headroom, rem_lease * 0.25)),
                    )
                if requested > 0.0 and effective_timeout <= 0.0:
                    expired = True
                elif extend:
                    lease.lease_expires_at = next_exp
                    lease.last_heartbeat_at = now
        if expired:
            self._settle_expired_if_eligible(
                lease,
                reason="MCP 领单租约已过期，无法继续验证",
                usage_snapshot=usage_snapshot,
            )
        return effective_timeout

    def _run_verify(
        self,
        handle: Any,
        commands: list[Any],
        python_paths: list[str],
        *,
        lease: McpLease | None = None,
        dispatch_id: str = "",
        isolated: bool = False,
        total_timeout_override: float | None = None,
        expected_snapshot_files: dict[str, str] | None = None,
        expected_git_base: str | None = None,
    ) -> Any:
        did = lease.dispatch_id if lease is not None else str(dispatch_id or "")
        need_isolated = bool(isolated) or (
            lease is not None and self._requires_isolated_verify(lease.role, lease.job)
        )

        state_unknown = {"hit": False}

        def _cancel_check() -> bool:
            _cancel_check._state_unknown = False  # type: ignore[attr-defined]
            cs = self._query_dispatch_cancelled(did)
            if cs is None:
                if need_isolated:
                    state_unknown["hit"] = True
                    _cancel_check._state_unknown = True  # type: ignore[attr-defined]
                    return True
                return self._is_scheduler_stopped()
            return cs is True or self._is_scheduler_stopped()

        _cancel_check._state_unknown = False  # type: ignore[attr-defined]

        def _map_unknown(res: Any) -> Any:
            if state_unknown["hit"] and str(getattr(res, "reason_code", "") or "") == "task_cancelled":
                return VerifyResult(
                    ok=False,
                    passed_count=int(getattr(res, "passed_count", 0) or 0),
                    total_count=int(getattr(res, "total_count", len(commands)) or 0),
                    reason_code="mcp_state_unavailable",
                    failure={
                        "checkName": "verify-cancel-check",
                        "exitCode": None,
                        "outputPreview": "dispatch cancellation state unavailable during verification",
                    },
                )
            return res

        def _on_proc_meta(meta: dict[str, Any]) -> None:
            if not isinstance(meta, dict):
                return
            clean_meta = {
                k: v for k, v in meta.items()
                if k not in ("transmittedPrompt", "transmittedMentionIds")
            }
            m_state = str(clean_meta.get("state") or "")
            clear_ids = m_state in ("launching", "drained") or (
                m_state == "cleanup_pending" and not clean_meta.get("procDrainUnverified")
            )
            self.store.mark_dispatch_runtime(
                did,
                pid=None if clear_ids else clean_meta.get("pid"),
                pgid=None if clear_ids else clean_meta.get("pgid"),
                proc_meta=clean_meta,
                clear_pid=clear_ids,
            )

        def _accepts_kw(fn: Any, key: str) -> bool:
            try:
                sig = inspect.signature(fn)
            except (TypeError, ValueError):
                return False
            return key in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )

        def _filter_kwargs(fn: Any, values: dict[str, Any]) -> dict[str, Any]:
            try:
                sig = inspect.signature(fn)
            except (TypeError, ValueError):
                return dict(values)
            params = sig.parameters
            if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                return dict(values)
            return {k: v for k, v in values.items() if k in params}

        effective_total_timeout = (
            self.verify_total_timeout_sec
            if total_timeout_override is None
            else float(total_timeout_override)
        )
        verify_kwargs: dict[str, Any] = {
            "cancel_check": _cancel_check,
            "on_proc_meta": _on_proc_meta,
            "total_timeout": effective_total_timeout,
        }
        if need_isolated:
            verify_kwargs["isolated"] = True
        runner = getattr(self.runtime, "run_verify", None)
        if callable(runner):
            if need_isolated and not _accepts_kw(runner, "isolated"):
                return VerifyResult(
                    ok=False,
                    passed_count=0,
                    total_count=len(commands),
                    reason_code="isolated_verify_unavailable",
                    failure={
                        "checkName": "isolated-docker-preflight",
                        "exitCode": -1,
                        "outputPreview": "runtime does not support isolated verification",
                    },
                )
            kw = _filter_kwargs(runner, verify_kwargs)
            if expected_snapshot_files is not None and _accepts_kw(runner, "expected_snapshot_files"):
                kw["expected_snapshot_files"] = expected_snapshot_files
            if expected_git_base and _accepts_kw(runner, "expected_git_base"):
                kw["expected_git_base"] = expected_git_base
            # Resolve legacy calling conventions before execution. A TypeError
            # raised inside a runner must never launch the same job again.
            try:
                signature = inspect.signature(runner)
            except (TypeError, ValueError):
                return _map_unknown(runner(handle, commands, extra_pythonpath=python_paths, **kw))
            for args, options in (
                ((handle, commands), {**kw, "extra_pythonpath": python_paths}),
                ((handle, commands, python_paths), kw),
                ((handle, commands), kw),
            ):
                try:
                    signature.bind(*args, **options)
                except TypeError:
                    continue
                return _map_unknown(runner(*args, **options))
            raise StoreError("isolated_verify_unavailable" if need_isolated else "verify_hook_config_invalid",
                             "验测运行时参数不兼容", status=503 if need_isolated else 400)
        verify_fn = getattr(self.runtime, "run_verification", None)
        if callable(verify_fn):
            if need_isolated and not _accepts_kw(verify_fn, "isolated"):
                return VerifyResult(
                    ok=False,
                    passed_count=0,
                    total_count=len(commands),
                    reason_code="isolated_verify_unavailable",
                    failure={
                        "checkName": "isolated-docker-preflight",
                        "exitCode": -1,
                        "outputPreview": "runtime does not support isolated verification",
                    },
                )
            kw = _filter_kwargs(verify_fn, verify_kwargs)
            if expected_snapshot_files is not None and _accepts_kw(verify_fn, "expected_snapshot_files"):
                kw["expected_snapshot_files"] = expected_snapshot_files
            if expected_git_base and _accepts_kw(verify_fn, "expected_git_base"):
                kw["expected_git_base"] = expected_git_base
            return _map_unknown(verify_fn(handle, commands, python_paths, **kw))
        raise RuntimeError("runtime_missing_verify_entrypoint")

    def _assert_retry_still_eligible(
        self,
        lease: McpLease,
        *,
        usage_snapshot: Any = _UNSET,
        conclusion: str = "",
        verify_failure: dict[str, Any] | None = None,
        attempt_no: int = 0,
        max_attempts: int = 0,
        attempt_committed: bool = False,
    ) -> dict[str, Any] | None:
        """恢复动作完成后、返回原地重试或 503 之前统一复核最终重试资格（不续租、不重复记费）。"""
        with self._lock:
            if self._leases.get(lease.dispatch_id) is not lease:
                raise StoreError(
                    "mcp_lease_not_found",
                    f"未找到 MCP 领单租约: {lease.dispatch_id}",
                    status=404,
                )
        drain_held = self._query_dispatch_drain_held(lease.dispatch_id)
        if drain_held is True:
            drain_conclusion = conclusion or "旧执行容器或进程排空未确认，已冻结现场，禁止继续重试"
            settled_fail = self._settle_drain_held(
                lease,
                summary=drain_conclusion,
                verify_failure=verify_failure,
                usage_snapshot=usage_snapshot,
            )
            return self._settled_failure_response(
                submit_attempt=attempt_no,
                max_submit_attempts=max_attempts,
                reason_code="orphan_process_drain_unverified",
                conclusion=drain_conclusion,
                verify_failure=verify_failure,
                settled=settled_fail is not None,
            )
        if drain_held is None:
            raise StoreError(
                "mcp_state_unavailable",
                "暂无法读取派发排空状态，请稍后重试",
                status=503,
                details={"attemptCommitted": True} if attempt_committed else None,
            )
        cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
        if cancel_state is True:
            return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
        if cancel_state is None:
            raise StoreError(
                "mcp_state_unavailable",
                "暂无法读取派发状态，请稍后重试",
                status=503,
                details={"attemptCommitted": True} if attempt_committed else None,
            )
        with self._lock:
            if self._leases.get(lease.dispatch_id) is not lease:
                raise StoreError(
                    "mcp_lease_not_found",
                    f"未找到 MCP 领单租约: {lease.dispatch_id}",
                    status=404,
                )
            now_check = time.time()
            cur_exp = float(lease.lease_expires_at or 0.0)
            base_created = lease.created_at if lease.created_at > 0 else now_check
            cap = base_created + _LEASE_EXTEND_CAP_SEC
            expired = now_check >= cur_exp or now_check >= cap
        if expired:
            self._settle_expired(lease, usage_snapshot=usage_snapshot)
            raise StoreError(
                "mcp_lease_expired",
                "MCP 领单租约已过期，无法继续原地重试",
                status=409,
            )
        return None

    def _submit_code(
        self,
        lease: McpLease,
        *,
        role: str,
        summary: str,
        attempt_no: int,
        max_attempts: int,
        usage_snapshot: Any = _UNSET,
        replay_verify: dict[str, Any] | None = None,
        replay_commit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        handle = lease.handle
        paths = [str(p) for p in ((lease.job or {}).get("paths") or [])]
        worktree_path = str(getattr(handle, "worktree_dir", "") or lease.worktree_path or "")

        def _settle_committed(commit_record: dict[str, Any]) -> dict[str, Any]:
            drain_after_commit = self._query_dispatch_drain_held(lease.dispatch_id)
            if drain_after_commit is True:
                conclusion = "旧执行容器或进程排空未确认，已冻结现场，禁止提交结算"
                settled_fail = self._settle_drain_held(
                    lease,
                    summary=conclusion,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="orphan_process_drain_unverified",
                    conclusion=conclusion,
                    settled=settled_fail is not None,
                )
            if drain_after_commit is None:
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发排空状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True},
                )
            cancel_after_commit = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_after_commit is True:
                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
            # If cancel_after_commit is None, fall through to _finish_success (cleanup_worktree=False),
            # which authoritatively checks SQLite inside BEGIN IMMEDIATE without deleting the worktree.
            changed_files = [str(p) for p in (commit_record.get("changed_files") or [])]
            commit_sha = str(commit_record.get("commit_sha") or "")
            diff_stats = dict(commit_record.get("diff_stats") or {})
            rec_verified_count = int(commit_record.get("verified_count") or 0)
            final_summary = str(commit_record.get("summary") or summary or "") or "已完成代码改动并通过验收"
            delivery = {
                "changedPaths": changed_files,
                "changedFiles": changed_files,
                "changedCount": len(changed_files),
                "changedFileCount": len(changed_files),
                "diffStats": diff_stats,
                "verifiedCount": rec_verified_count,
                "verifyPassedCount": rec_verified_count,
                "deliverySummary": final_summary,
                "actualModel": lease.actual_model,
                "salvaged": False,
                "source": "mcp_bridge",
                "mcpRole": role,
                "submitAttempts": int(attempt_no),
            }
            settled = self._finish_success(
                lease,
                summary=final_summary,
                commit_sha=commit_sha,
                delivery=delivery,
                usage_snapshot=usage_snapshot,
            )
            outcome, disp_entry = self._inspect_settled_dispatch(
                settled, lease.dispatch_id, expected_commit_sha=commit_sha,
            )
            if outcome == "cancelled":
                self._cleanup_lease_worktree(lease)
                return {"ok": False, "code": "dispatch_cancelled", "cancelled": True}
            if outcome == "accepted":
                self._cleanup_lease_worktree(lease)
                return {
                    "ok": True,
                    "accepted": True,
                    "settled": True,
                    "commitSha": commit_sha,
                    "changedFiles": changed_files,
                }
            if outcome == "failed":
                rc = str((disp_entry or {}).get("reasonCode") or "dispatch_already_settled")
                return {
                    "ok": False,
                    "accepted": False,
                    "settled": True,
                    "code": rc,
                    "commitSha": "",
                    "changedFiles": [],
                }
            return {
                "ok": True,
                "accepted": False,
                "settled": False,
                "settlementPending": True,
                "commitSha": commit_sha,
                "changedFiles": changed_files,
            }

        if replay_commit is not None:
            return _settle_committed(replay_commit)

        if handle is None:
            conclusion = "代码卡片缺少隔离工作树，无法验收提交"
            settled_fail = self._settle_failure(
                lease,
                reason_code="worktree_prepare_failed",
                summary=conclusion,
                capture_handoff=True,
                usage_snapshot=usage_snapshot,
            )
            return self._settled_failure_response(
                submit_attempt=attempt_no,
                max_submit_attempts=max_attempts,
                reason_code="worktree_prepare_failed",
                conclusion=conclusion,
                settled=settled_fail is not None,
            )

        def _restore_editing() -> None:
            with self._lock:
                if self._leases.get(lease.dispatch_id) is not lease:
                    return
            if self._query_dispatch_drain_held(lease.dispatch_id) is not False:
                return
            if self._query_dispatch_cancelled(lease.dispatch_id) is not False:
                return
            try:
                self._mark_status(lease, "running")
            except Exception:
                pass
            with self._lock:
                if self._leases.get(lease.dispatch_id) is not lease:
                    return
                lease.phase = "editing"
            try:
                self._reattach_repo_map(handle, paths)
            except Exception:
                pass

        def _supports_kwarg(fn: Any, kw_name: str) -> bool:
            target = fn
            seen_ids: set[int] = set()
            sentinel = object()
            while target is not None and id(target) not in seen_ids:
                seen_ids.add(id(target))
                wrapped = getattr(target, "_mock_wraps", None)
                if wrapped is None:
                    wrapped = getattr(target, "__wrapped__", sentinel)
                    if wrapped is sentinel:
                        break
                target = wrapped
            try:
                params = inspect.signature(target).parameters
            except (TypeError, ValueError):
                return False
            return kw_name in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )

        def _reject_content_drift() -> dict[str, Any]:
            drain_now = self._query_dispatch_drain_held(lease.dispatch_id)
            if drain_now is True:
                drain_conclusion = "旧执行容器或进程排空未确认，已冻结现场，禁止继续提交"
                settled_fail = self._settle_drain_held(
                    lease,
                    summary=drain_conclusion,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="orphan_process_drain_unverified",
                    conclusion=drain_conclusion,
                    settled=settled_fail is not None,
                )
            if drain_now is None:
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发排空状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True},
                )
            cancel_now = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_now is True:
                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
            if cancel_now is None:
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True},
                )
            conclusion = "待重放的工作区内容已发生变更，拒绝使用旧验证结果提交"
            if attempt_no >= max_attempts:
                settled_fail = self._settle_failure(
                    lease,
                    reason_code="mcp_verify_content_drift",
                    summary=conclusion,
                    capture_handoff=True,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="mcp_verify_content_drift",
                    conclusion=conclusion,
                    settled=settled_fail is not None,
                )
            self._record_retry_attempt_usage(lease, None if usage_snapshot is _UNSET else usage_snapshot)
            with self._lock:
                lease.pending_verify_result = None
                lease.pending_usage_snapshot = None
                lease.phase = "thinking"
            try:
                self._mark_status(lease, "running")
            except Exception:
                pass
            try:
                self._reattach_repo_map(handle, paths)
            except Exception:
                pass
            raise StoreError(
                "mcp_verify_content_drift",
                conclusion,
                status=409,
                details={"attemptCommitted": True},
            )

        def _replay_content_unchanged(
            expected_fingerprint: str,
            expected_candidate_paths: list[str] | None = None,
        ) -> bool:
            try:
                scope_res_check = self.runtime.check_scoped_changes(handle, paths)
            except Exception as exc:
                raise StoreError(
                    "mcp_state_unavailable",
                    f"暂无法校验工作区写域，请稍后重试: {exc}",
                    status=503,
                    details={"attemptCommitted": True},
                ) from exc
            if not bool(getattr(scope_res_check, "ok", False)):
                return False
            cur_candidates = sorted(
                str(p) for p in (getattr(scope_res_check, "changed_paths", None) or [])
                if str(p).strip()
            )
            if not cur_candidates:
                cur_candidates = sorted(str(p) for p in paths if str(p).strip())
            expected_candidates = [
                str(p) for p in (expected_candidate_paths or []) if str(p).strip()
            ]
            if expected_candidates and cur_candidates != expected_candidates:
                return False
            linked = getattr(handle, "linked_mounts", None)
            return (
                _fingerprint_scoped_worktree(
                    worktree_path,
                    cur_candidates,
                    linked_mounts=linked,
                    from_git_candidates=True,
                    attempt_committed=True,
                )
                == expected_fingerprint
            )

        try:
            if replay_verify is None and self._requires_isolated_verify(lease.role, lease.job):
                self._require_isolated_verify_ready(_json_list(lease.job.get("verifyCommands"), []))

            detach = (
                getattr(self.runtime, "detach_repo_map", None)
                if replay_verify is None
                else None
            )
            if callable(detach):
                detached = False
                try:
                    detached = bool(detach(handle))
                    if not detached:
                        time.sleep(0.05)
                        detached = bool(detach(handle))
                except Exception:
                    detached = False
                if not detached:
                    conclusion = "无法在验收前清理临时 .teamup/repo-map.md"
                    settled_fail = self._settle_failure(
                        lease,
                        reason_code="worktree_prepare_failed",
                        summary=conclusion,
                        capture_handoff=False,
                        usage_snapshot=usage_snapshot,
                    )
                    return self._settled_failure_response(
                        submit_attempt=attempt_no,
                        max_submit_attempts=max_attempts,
                        reason_code="worktree_prepare_failed",
                        conclusion=conclusion,
                        settled=settled_fail is not None,
                    )

            if replay_verify is None and self._require_dispatch_cancel_state(lease):
                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)

            try:
                scope_res = None
                if replay_verify is None:
                    scope_res = self.runtime.check_scoped_changes(handle, paths)
            except Exception as exc:
                conclusion = _redact_bounded(f"写域校验异常：{exc}", 240)
                settled_fail = self._settle_failure(
                    lease,
                    reason_code="worktree_prepare_failed",
                    summary=conclusion,
                    capture_handoff=True,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="worktree_prepare_failed",
                    conclusion=conclusion,
                    settled=settled_fail is not None,
                )

            if replay_verify is None and not getattr(scope_res, "ok", False):
                scope_rc = str(getattr(scope_res, "reason_code", "") or "headless_write_scope_mismatch")
                out_of_scope = [str(p) for p in (getattr(scope_res, "out_of_scope_paths", None) or [])]
                out_details = self._resolve_scope_mismatch_details(scope_res, handle=handle, default_stage="worker")
                conclusion = self._scope_conclusion(scope_res, out_details)
                if attempt_no < max_attempts:
                    self._record_retry_attempt_usage(lease, None if usage_snapshot is _UNSET else usage_snapshot)
                    self._mark_status(lease, "running")
                    lease.phase = "thinking"
                    self._reattach_repo_map(handle, paths)
                    self._extend_lease(lease, 600)
                    self._write_live_progress(
                        lease,
                        phase="thinking",
                        current_action=conclusion,
                        message=conclusion,
                        notify=True,
                    )
                    return self._retry_in_place_response(
                        submit_attempt=attempt_no,
                        max_submit_attempts=max_attempts,
                        reason_code=scope_rc,
                        conclusion=conclusion,
                        out_of_scope_paths=out_of_scope,
                        scope_mismatch_details=out_details,
                        worktree_path=worktree_path,
                    )
                settled_fail = self._settle_failure(
                    lease,
                    reason_code=scope_rc,
                    summary=conclusion,
                    capture_handoff=True,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code=scope_rc,
                    conclusion=conclusion,
                    out_of_scope_paths=out_of_scope,
                    scope_mismatch_details=out_details,
                    settled=settled_fail is not None,
                )

            candidate_paths: list[str] = []
            replay_candidate_paths: list[str] = []
            pre_verify_changed_set: set[str] = set()
            expected_blob_hashes: dict[str, set[str]] = {}
            expected_snapshot_hashes: dict[str, str] = {}
            expected_modes: dict[str, str] = {}
            if replay_verify is None:
                pre_verify_changed_set = {
                    _strip_dot_slash(str(p))
                    for p in (getattr(scope_res, "changed_paths", None) or [])
                    if str(p).strip()
                }
                candidate_paths = sorted(
                    str(p) for p in (getattr(scope_res, "changed_paths", None) or [])
                    if str(p).strip()
                )
                if not candidate_paths:
                    candidate_paths = sorted(str(p) for p in paths if str(p).strip())
            else:
                replay_candidate_paths = [
                    str(p) for p in (replay_verify.get("verified_candidate_paths") or [])
                    if str(p).strip()
                ]
                raw_pre_verify = replay_verify.get("pre_verify_changed")
                if isinstance(raw_pre_verify, (list, tuple, set, frozenset)):
                    pre_verify_changed_set = {
                        _strip_dot_slash(str(p)) for p in raw_pre_verify if str(p).strip()
                    }
                else:
                    pre_verify_changed_set = {
                        _strip_dot_slash(str(p)) for p in replay_candidate_paths if str(p).strip()
                    }
                candidate_paths = list(replay_candidate_paths)
                raw_blob_hashes = replay_verify.get("verified_blob_hashes")
                if isinstance(raw_blob_hashes, dict):
                    for rel_key, hash_vals in raw_blob_hashes.items():
                        if isinstance(hash_vals, (set, frozenset, list, tuple)):
                            expected_blob_hashes[str(rel_key)] = {
                                str(tok).lower() for tok in hash_vals
                            }
                        elif hash_vals is not None:
                            expected_blob_hashes[str(rel_key)] = {str(hash_vals).lower()}
                raw_snapshot_hashes = replay_verify.get("verified_snapshot_hashes")
                if isinstance(raw_snapshot_hashes, dict):
                    for rel_key, sha_val in raw_snapshot_hashes.items():
                        if sha_val is not None:
                            expected_snapshot_hashes[str(rel_key)] = str(sha_val)
                raw_modes = replay_verify.get("verified_modes")
                if isinstance(raw_modes, dict):
                    for rel_key, mode_val in raw_modes.items():
                        if mode_val is not None:
                            expected_modes[str(rel_key)] = str(mode_val)

            verify_commands = list((lease.job or {}).get("verifyCommands") or [])
            verify_python_path = [str(p) for p in ((lease.job or {}).get("verifyPythonPath") or [])]
            verified_count = 0
            verified_fp = ""
            if verify_commands:
                if replay_verify is not None:
                    verified_fp = str(replay_verify.get("verified_fingerprint") or "")
                    verify_res = VerifyResult(
                        ok=bool(replay_verify.get("ok", False)),
                        passed_count=int(replay_verify.get("passed_count", 0) or 0),
                        total_count=len(verify_commands),
                        reason_code=str(replay_verify.get("reason_code", "") or ""),
                        failure=(
                            dict(replay_verify["failure"])
                            if isinstance(replay_verify.get("failure"), dict)
                            else None
                        ),
                        pending_proc_meta=replay_verify.get("pending_proc_meta"),
                    )
                else:
                    if self._requires_isolated_verify(lease.role, lease.job):
                        self._require_isolated_verify_ready(_json_list(lease.job.get("verifyCommands"), []))
                    try:
                        verify_timeout = self._prepare_verify_lease_budget(lease, usage_snapshot=usage_snapshot)
                    except StoreError as exc:
                        if exc.code == "dispatch_cancelled":
                            return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
                        raise
                    self._mark_status(lease, "verifying")
                    lease.phase = "verifying"
                    self._write_live_progress(
                        lease,
                        phase="verifying",
                        current_action="运行门禁验收命令",
                        notify=True,
                    )
                    expected_blob_hashes = {}
                    expected_snapshot_hashes = {}
                    expected_modes = {}
                    eff_base = str(
                        getattr(handle, "effective_base", "")
                        or getattr(handle, "base_commit", "")
                        or ""
                    )
                    verified_fp = _fingerprint_scoped_worktree(
                        worktree_path,
                        candidate_paths,
                        linked_mounts=getattr(handle, "linked_mounts", None),
                        blob_hashes_out=expected_blob_hashes,
                        snapshot_hashes_out=expected_snapshot_hashes,
                        modes_out=expected_modes,
                        from_git_candidates=True,
                        eff_base=eff_base,
                        attempt_committed=False,
                    )
                    try:
                        verify_timeout = self._prepare_verify_lease_budget(
                            lease,
                            extend=False,
                            usage_snapshot=usage_snapshot,
                        )
                    except StoreError as exc:
                        if exc.code == "dispatch_cancelled":
                            return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
                        raise
                    try:
                        pass_git_base = None
                        if self._requires_isolated_verify(lease.role, lease.job):
                            if getattr(self.runtime, "name", "") == "local_worktree":
                                if not eff_base or getattr(handle, "checkout_pin", None) is None:
                                    raise StoreError("isolated_verify_unavailable", "缺少派发时的验测基线", status=503)
                                pass_git_base = eff_base
                            elif eff_base:
                                try:
                                    (Path(worktree_path) / ".git").lstat()
                                except FileNotFoundError:
                                    pass  # Non-Git runtime
                                except OSError as exc:
                                    raise StoreError(
                                        "isolated_verify_unavailable",
                                        "无法读取隔离工作树元数据，请稍后重试",
                                        status=503,
                                    ) from exc
                                else:
                                    pass_git_base = eff_base
                        verify_res = self._run_verify(
                            handle,
                            verify_commands,
                            verify_python_path,
                            lease=lease,
                            total_timeout_override=verify_timeout,
                            expected_snapshot_files=dict(expected_snapshot_hashes),
                            expected_git_base=pass_git_base,
                        )
                    except JobDrainUnverified as exc:
                        pending_meta = getattr(exc, "pending_meta", None)
                        if not isinstance(pending_meta, dict) or not pending_meta:
                            pending_meta = {"procDrainUnverified": True, "drainHeld": True}
                        verify_res = VerifyResult(
                            ok=False,
                            passed_count=0,
                            total_count=len(verify_commands),
                            reason_code="orphan_process_drain_unverified",
                            failure={
                                "checkName": "isolated-docker-drain",
                                "exitCode": None,
                                "outputPreview": _redact_bounded(str(exc), 1200),
                            },
                            pending_proc_meta=dict(pending_meta),
                        )
                    except JobLaunchUnstarted as exc:
                        if self._requires_isolated_verify(lease.role, lease.job):
                            verify_res = VerifyResult(
                                ok=False,
                                passed_count=0,
                                total_count=len(verify_commands),
                                reason_code="isolated_verify_unavailable",
                                failure={
                                    "checkName": "isolated-docker-launch",
                                    "exitCode": -1,
                                    "outputPreview": _redact_bounded(str(exc), 1200),
                                },
                            )
                        else:
                            verify_res = VerifyResult(
                                ok=False,
                                passed_count=0,
                                total_count=len(verify_commands),
                                reason_code="verify_hook_failed",
                                failure={
                                    "checkName": "verify",
                                    "exitCode": -1,
                                    "outputPreview": _redact_bounded(str(exc), 1200),
                                },
                            )
                    except StoreError as exc:
                        if exc.code == "orphan_process_drain_unverified":
                            verify_res = VerifyResult(
                                ok=False,
                                passed_count=0,
                                total_count=len(verify_commands),
                                reason_code="orphan_process_drain_unverified",
                                failure={
                                    "checkName": "isolated-docker-drain",
                                    "exitCode": None,
                                    "outputPreview": _redact_bounded(str(exc), 1200),
                                },
                            )
                        elif exc.code in ("isolated_verify_unavailable", "mcp_state_unavailable"):
                            raise
                        else:
                            verify_res = VerifyResult(
                                ok=False,
                                passed_count=0,
                                total_count=len(verify_commands),
                                reason_code="verify_hook_failed",
                                failure={
                                    "checkName": "verify",
                                    "exitCode": -1,
                                    "outputPreview": _redact_bounded(str(exc), 1200),
                                },
                            )
                    except Exception as exc:
                        verify_res = VerifyResult(
                            ok=False,
                            passed_count=0,
                            total_count=len(verify_commands),
                            reason_code="verify_hook_failed",
                            failure={
                                "checkName": "verify",
                                "exitCode": -1,
                                "outputPreview": _redact_bounded(str(exc), 1200),
                            },
                        )
                verify_rc_raw = str(getattr(verify_res, "reason_code", "") or "")
                if getattr(verify_res, "prelaunch_unavailable", False) is True:
                    verify_rc_raw = "isolated_verify_unavailable"
                verify_executed = verify_rc_raw not in ("isolated_verify_unavailable", "mcp_state_unavailable")
                if verify_executed:
                    with self._lock:
                        lease.pending_usage_snapshot = (
                            dict(usage_snapshot) if isinstance(usage_snapshot, dict) else None
                        )
                        lease.pending_verify_result = {
                            "ok": bool(getattr(verify_res, "ok", False)),
                            "passed_count": int(getattr(verify_res, "passed_count", 0) or 0),
                            "reason_code": verify_rc_raw,
                            "failure": (
                                _sanitize_verify_failure(
                                    getattr(verify_res, "failure", None),
                                    fallback_reason=verify_rc_raw,
                                )
                                if not getattr(verify_res, "ok", False)
                                else None
                            ),
                            "pending_proc_meta": getattr(verify_res, "pending_proc_meta", None),
                            "attempt_no": attempt_no,
                            "max_attempts": max_attempts,
                            "summary": summary,
                            "verified_fingerprint": verified_fp,
                            "verified_candidate_paths": list(candidate_paths),
                            "pre_verify_changed": sorted(pre_verify_changed_set),
                            "verified_blob_hashes": {
                                rel: set(hashes) for rel, hashes in expected_blob_hashes.items()
                            },
                            "verified_snapshot_hashes": dict(expected_snapshot_hashes),
                            "verified_modes": dict(expected_modes),
                        }
                drain_held_after = self._query_dispatch_drain_held(lease.dispatch_id)
                if verify_rc_raw == "orphan_process_drain_unverified" or drain_held_after is True:
                    sanitized_failure = _sanitize_verify_failure(
                        getattr(verify_res, "failure", None),
                        fallback_reason="orphan_process_drain_unverified",
                    )
                    conclusion = self._verify_conclusion("orphan_process_drain_unverified", sanitized_failure)
                    settled_fail = self._settle_drain_held(
                        lease,
                        summary=conclusion,
                        verify_failure=sanitized_failure,
                        usage_snapshot=usage_snapshot,
                        proc_meta=getattr(verify_res, "pending_proc_meta", None),
                    )
                    return self._settled_failure_response(
                        submit_attempt=attempt_no,
                        max_submit_attempts=max_attempts,
                        reason_code="orphan_process_drain_unverified",
                        conclusion=conclusion,
                        verify_failure=sanitized_failure,
                        settled=settled_fail is not None,
                    )
                if drain_held_after is None:
                    raise StoreError(
                        "mcp_state_unavailable",
                        "暂无法读取派发排空状态，请稍后重试",
                        status=503,
                        details={"attemptCommitted": True} if verify_executed else None,
                    )
                verify_cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
                if verify_rc_raw == "task_cancelled" or verify_cancel_state is True:
                    return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
                if verify_rc_raw == "mcp_state_unavailable" or verify_cancel_state is None:
                    raise StoreError(
                        "mcp_state_unavailable",
                        "暂无法读取派发状态，请稍后重试",
                        status=503,
                        details={"attemptCommitted": True} if verify_executed else None,
                    )
                if verify_rc_raw == "mcp_verify_content_drift":
                    return _reject_content_drift()
                if verify_rc_raw == "isolated_verify_unavailable":
                    if time.time() >= float(lease.lease_expires_at or 0.0):
                        try:
                            self._settle_expired_if_eligible(
                                lease,
                                reason="MCP 领单租约已过期，无法继续重试验证",
                                usage_snapshot=usage_snapshot,
                            )
                        except StoreError as exc:
                            if exc.code == "dispatch_cancelled":
                                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
                            raise
                    vf_raw = getattr(verify_res, "failure", None)
                    vf_check = vf_raw.get("checkName") if isinstance(vf_raw, dict) else ""
                    if vf_check == "isolated-docker-slot":
                        msg = "Docker 隔离验证槽位正忙，请稍后重试"
                    elif vf_check == "isolated-snapshot-verify":
                        msg = "隔离快照基线校验基础设施暂不可用，请稍后重试"
                    else:
                        msg = "Docker 隔离验证运行时不可用，请稍后重试"
                    raise StoreError("isolated_verify_unavailable", msg, status=503)
                if getattr(verify_res, "ok", False):
                    verified_count = int(getattr(verify_res, "passed_count", 0) or 0)
                else:
                    verify_rc = str(getattr(verify_res, "reason_code", "") or "verify_hook_failed")
                    sanitized_failure = _sanitize_verify_failure(
                        getattr(verify_res, "failure", None),
                        fallback_reason=verify_rc,
                    )
                    conclusion = self._verify_conclusion(verify_rc, sanitized_failure)
                    if attempt_no < max_attempts:
                        retry_expired = False
                        with self._lock:
                            if self._leases.get(lease.dispatch_id) is not lease:
                                raise StoreError(
                                    "mcp_lease_not_found",
                                    f"未找到 MCP 领单租约: {lease.dispatch_id}",
                                    status=404,
                                )
                            now_retry = time.time()
                            cur_exp_r = float(lease.lease_expires_at or 0.0)
                            base_created_r = lease.created_at if lease.created_at > 0 else now_retry
                            cap_r = base_created_r + _LEASE_EXTEND_CAP_SEC
                            if now_retry >= cur_exp_r or now_retry >= cap_r:
                                retry_expired = True
                            else:
                                lease.lease_expires_at = min(cap_r, max(cur_exp_r, now_retry + 600.0))
                                lease.last_heartbeat_at = now_retry
                        if retry_expired:
                            drain_held_r = self._query_dispatch_drain_held(lease.dispatch_id)
                            if drain_held_r is True:
                                settled_fail = self._settle_drain_held(
                                    lease,
                                    summary=conclusion,
                                    verify_failure=sanitized_failure,
                                    usage_snapshot=usage_snapshot,
                                )
                                return self._settled_failure_response(
                                    submit_attempt=attempt_no,
                                    max_submit_attempts=max_attempts,
                                    reason_code="orphan_process_drain_unverified",
                                    conclusion=conclusion,
                                    verify_failure=sanitized_failure,
                                    settled=settled_fail is not None,
                                )
                            if drain_held_r is None:
                                raise StoreError(
                                    "mcp_state_unavailable",
                                    "暂无法读取派发排空状态，请稍后重试",
                                    status=503,
                                    details={"attemptCommitted": True},
                                )
                            cancel_r = self._query_dispatch_cancelled(lease.dispatch_id)
                            if cancel_r is True:
                                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
                            if cancel_r is None:
                                raise StoreError(
                                    "mcp_state_unavailable",
                                    "暂无法读取派发状态，请稍后重试",
                                    status=503,
                                    details={"attemptCommitted": True},
                                )
                            self._settle_expired(lease, usage_snapshot=usage_snapshot)
                            raise StoreError("mcp_lease_expired", "MCP 领单租约已达续约上限且已过期，无法继续原地重试", status=409)
                        self._record_retry_attempt_usage(lease, None if usage_snapshot is _UNSET else usage_snapshot)
                        with self._lock:
                            lease.pending_verify_result = None
                            lease.pending_usage_snapshot = None
                        self._mark_status(lease, "running")
                        lease.phase = "thinking"
                        self._reattach_repo_map(handle, paths)
                        self._write_live_progress(
                            lease,
                            phase="thinking",
                            current_action=conclusion,
                            message=conclusion,
                            notify=True,
                        )
                        terminal_res = self._assert_retry_still_eligible(
                            lease,
                            usage_snapshot=usage_snapshot,
                            conclusion=conclusion,
                            verify_failure=sanitized_failure,
                            attempt_no=attempt_no,
                            max_attempts=max_attempts,
                            attempt_committed=True,
                        )
                        if terminal_res is not None:
                            return terminal_res
                        return self._retry_in_place_response(
                            submit_attempt=attempt_no,
                            max_submit_attempts=max_attempts,
                            reason_code=verify_rc,
                            conclusion=conclusion,
                            verify_failure=sanitized_failure,
                            worktree_path=worktree_path,
                        )
                    settled_fail = self._settle_failure(
                        lease,
                        reason_code=verify_rc,
                        summary=conclusion,
                        verify_failure=sanitized_failure,
                        capture_handoff=True,
                        usage_snapshot=usage_snapshot,
                    )
                    return self._settled_failure_response(
                        submit_attempt=attempt_no,
                        max_submit_attempts=max_attempts,
                        reason_code=verify_rc,
                        conclusion=conclusion,
                        verify_failure=sanitized_failure,
                        settled=settled_fail is not None,
                    )

            if replay_verify is not None and bool(replay_verify.get("ok", False)):
                if not _replay_content_unchanged(
                    str(replay_verify.get("verified_fingerprint") or ""),
                    replay_candidate_paths,
                ):
                    return _reject_content_drift()
            drain_before_commit = self._query_dispatch_drain_held(lease.dispatch_id)
            if drain_before_commit is True:
                conclusion = "旧执行容器或进程排空未确认，已冻结现场，禁止提交"
                settled_fail = self._settle_drain_held(
                    lease,
                    summary=conclusion,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="orphan_process_drain_unverified",
                    conclusion=conclusion,
                    settled=settled_fail is not None,
                )
            if drain_before_commit is None:
                with self._lock:
                    pending_attempt = lease.pending_verify_result is not None
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发排空状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True} if pending_attempt else None,
                )
            cancel_before_commit = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_before_commit is None:
                with self._lock:
                    pending_attempt = lease.pending_verify_result is not None
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True} if pending_attempt else None,
                )
            if cancel_before_commit:
                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
            linked_for_fp = getattr(handle, "linked_mounts", None)
            expected_commit_fp = (
                str(replay_verify.get("verified_fingerprint") or "")
                if replay_verify is not None and bool(replay_verify.get("ok", False))
                else ""
            )
            if expected_commit_fp:
                if not _replay_content_unchanged(expected_commit_fp, replay_candidate_paths):
                    return _reject_content_drift()
            elif verify_commands and locals().get("verified_fp"):
                if (
                    _fingerprint_scoped_worktree(
                        worktree_path,
                        candidate_paths,
                        linked_mounts=linked_for_fp,
                        from_git_candidates=True,
                        attempt_committed=True,
                    )
                    != str(locals()["verified_fp"])
                ):
                    return _reject_content_drift()
            drain_held_final = self._query_dispatch_drain_held(lease.dispatch_id)
            if drain_held_final is True:
                conclusion = "旧执行容器或进程排空未确认，已冻结现场，禁止提交"
                settled_fail = self._settle_drain_held(
                    lease,
                    summary=conclusion,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="orphan_process_drain_unverified",
                    conclusion=conclusion,
                    settled=settled_fail is not None,
                )
            if drain_held_final is None:
                with self._lock:
                    pending_attempt = lease.pending_verify_result is not None
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发排空状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True} if pending_attempt else None,
                )
            cancel_final = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_final is True:
                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
            if cancel_final is None:
                with self._lock:
                    pending_attempt = lease.pending_verify_result is not None
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True} if pending_attempt else None,
                )
        except StoreError as exc:
            if exc.code in ("isolated_verify_unavailable", "mcp_state_unavailable"):
                drain_held_exc = self._query_dispatch_drain_held(lease.dispatch_id)
                if drain_held_exc is True:
                    conclusion = "旧执行容器或进程排空未确认，已冻结现场，禁止继续提交"
                    settled_fail = self._settle_drain_held(
                        lease,
                        summary=conclusion,
                        usage_snapshot=usage_snapshot,
                    )
                    return self._settled_failure_response(
                        submit_attempt=attempt_no,
                        max_submit_attempts=max_attempts,
                        reason_code="orphan_process_drain_unverified",
                        conclusion=conclusion,
                        settled=settled_fail is not None,
                    )
                pre_expired = False
                if exc.code == "isolated_verify_unavailable" and drain_held_exc is False:
                    with self._lock:
                        now_pre = time.time()
                        base_pre = lease.created_at if lease.created_at > 0 else now_pre
                        cap_pre = base_pre + _LEASE_EXTEND_CAP_SEC
                        pre_expired = (
                            self._leases.get(lease.dispatch_id) is lease
                            and (now_pre >= float(lease.lease_expires_at or 0.0) or now_pre >= cap_pre)
                        )
                if pre_expired and self._query_dispatch_cancelled(lease.dispatch_id) is False:
                    self._settle_expired(lease, usage_snapshot=usage_snapshot)
                    raise StoreError("mcp_lease_expired", "MCP 领单租约已过期，无法继续重试验证", status=409) from exc
                if (exc.details or {}).get("attemptCommitted") is not True:
                    _restore_editing()
                if exc.code == "isolated_verify_unavailable":
                    terminal_res = self._assert_retry_still_eligible(
                        lease,
                        usage_snapshot=usage_snapshot,
                        conclusion="旧执行容器或进程排空未确认，已冻结现场，禁止继续提交",
                        attempt_no=attempt_no,
                        max_attempts=max_attempts,
                    )
                    if terminal_res is not None:
                        return terminal_res
            raise

        card_title = str((lease.job or {}).get("cardTitle") or lease.card_id or "")
        commit_msg = f"teamup({lease.task_ref}/{lease.card_id}): {card_title[:80]}"
        try:
            commit_fn = self.runtime.commit_scoped_changes
            commit_kwargs: dict[str, Any] = {}
            if expected_blob_hashes and _supports_kwarg(commit_fn, "expected_blob_hashes"):
                commit_kwargs["expected_blob_hashes"] = expected_blob_hashes
            if expected_modes and _supports_kwarg(commit_fn, "expected_modes"):
                commit_kwargs["expected_modes"] = expected_modes
            if verify_commands and _supports_kwarg(commit_fn, "pre_verify_changed"):
                commit_kwargs["pre_verify_changed"] = pre_verify_changed_set
            commit_res = commit_fn(handle, paths, commit_msg, **commit_kwargs)
        except Exception as exc:
            conclusion = _redact_bounded(f"写入提交失败：{exc}", 240)
            settled_fail = self._settle_failure(
                lease,
                reason_code="headless_cli_failed",
                summary=conclusion,
                capture_handoff=True,
                usage_snapshot=usage_snapshot,
            )
            return self._settled_failure_response(
                submit_attempt=attempt_no,
                max_submit_attempts=max_attempts,
                reason_code="headless_cli_failed",
                conclusion=conclusion,
                settled=settled_fail is not None,
            )
        if not getattr(commit_res, "ok", False):
            commit_rc_raw = str(getattr(commit_res, "reason_code", "") or "")
            if commit_rc_raw == "mcp_verify_content_drift":
                return _reject_content_drift()
            commit_rc = commit_rc_raw or "headless_write_scope_mismatch"
            out_of_scope = [str(p) for p in (getattr(commit_res, "out_of_scope_paths", None) or [])]
            out_details = self._resolve_scope_mismatch_details(commit_res, handle=handle, default_stage="verify")
            if commit_rc == "mcp_verify_mount_restore_failed":
                conclusion = "提交校验失败后无法恢复隔离工作树挂载，已冻结现场"
            else:
                conclusion = self._scope_conclusion(commit_res, out_details)
            settled_fail = self._settle_failure(
                lease,
                reason_code=commit_rc,
                summary=conclusion,
                capture_handoff=True,
                cleanup_worktree=(commit_rc != "mcp_verify_mount_restore_failed"),
                usage_snapshot=usage_snapshot,
            )
            return self._settled_failure_response(
                submit_attempt=attempt_no,
                max_submit_attempts=max_attempts,
                reason_code=commit_rc,
                conclusion=conclusion,
                out_of_scope_paths=out_of_scope,
                scope_mismatch_details=out_details,
                settled=settled_fail is not None,
            )
        commit_record: dict[str, Any] = {
            "commit_sha": str(getattr(commit_res, "commit_sha", "") or ""),
            "changed_files": [str(p) for p in (getattr(commit_res, "changed_paths", None) or [])],
            "diff_stats": dict(getattr(commit_res, "diff_stats", None) or {}),
            "verified_count": int(verified_count),
            "summary": summary,
            "attempt_no": int(attempt_no),
            "max_attempts": int(max_attempts),
        }
        with self._lock:
            lease.pending_verify_result = None
            lease.pending_commit_result = dict(commit_record)
            if isinstance(usage_snapshot, dict):
                lease.pending_usage_snapshot = dict(usage_snapshot)
        return _settle_committed(commit_record)

    def _submit_non_code(
        self,
        lease: McpLease,
        *,
        role: str,
        summary: str,
        attempt_no: int,
        max_attempts: int,
        usage_snapshot: Any = _UNSET,
    ) -> dict[str, Any]:
        if self._require_dispatch_cancel_state(lease):
            return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
        artifact_type = lease.artifact_type
        if artifact_type in ("consult", "research") and not summary:
            conclusion = "consult/research 卡片交付需要非空结论摘要 summary"
            if attempt_no < max_attempts:
                self._record_retry_attempt_usage(lease, None if usage_snapshot is _UNSET else usage_snapshot)
                lease.phase = "thinking"
                self._extend_lease(lease, 600)
                self._write_live_progress(
                    lease,
                    phase="thinking",
                    current_action=conclusion,
                    message=conclusion,
                    notify=True,
                )
                return self._retry_in_place_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="mcp_summary_required",
                    conclusion=conclusion,
                    worktree_path="",
                )
            settled_fail = self._settle_failure(
                lease,
                reason_code="mcp_summary_required",
                summary=conclusion,
                capture_handoff=False,
                usage_snapshot=usage_snapshot,
            )
            return self._settled_failure_response(
                submit_attempt=attempt_no,
                max_submit_attempts=max_attempts,
                reason_code="mcp_summary_required",
                conclusion=conclusion,
                settled=settled_fail is not None,
            )
        if self._require_dispatch_cancel_state(lease):
            return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
        final_summary = summary or "已完成非代码任务交回"
        delivery = {
            "deliverySummary": final_summary,
            "artifactType": artifact_type,
            "actualModel": lease.actual_model,
            "changedFiles": [],
            "changedPaths": [],
            "changedCount": 0,
            "changedFileCount": 0,
            "diffStats": {"files": 0, "added": 0, "deleted": 0},
            "verifiedCount": 0,
            "verifyPassedCount": 0,
            "salvaged": False,
            "source": "mcp_bridge",
            "mcpRole": role,
            "submitAttempts": int(attempt_no),
        }
        settled = self._finish_success(
            lease,
            summary=final_summary,
            commit_sha="",
            delivery=delivery,
            usage_snapshot=usage_snapshot,
        )
        outcome, disp_entry = self._inspect_settled_dispatch(settled, lease.dispatch_id)
        if outcome == "cancelled":
            return {"ok": False, "code": "dispatch_cancelled", "cancelled": True}
        if outcome == "accepted":
            return {
                "ok": True,
                "accepted": True,
                "settled": True,
                "commitSha": "",
                "changedFiles": [],
            }
        if outcome == "failed":
            rc = str((disp_entry or {}).get("reasonCode") or "dispatch_already_settled")
            return {
                "ok": False,
                "accepted": False,
                "settled": True,
                "code": rc,
                "commitSha": "",
                "changedFiles": [],
            }
        return {
            "ok": True,
            "accepted": False,
            "settled": False,
            "settlementPending": True,
            "commitSha": "",
            "changedFiles": [],
        }

    def _record_remote_policy_error(self, lease: McpLease, code: str) -> None:
        if code in _REMOTE_POLICY_EXCLUDE_CODES:
            with self._lock:
                lease.last_remote_policy_error = code

    def _clear_remote_policy_error(self, lease: McpLease) -> None:
        with self._lock:
            if lease.last_remote_policy_error:
                lease.last_remote_policy_error = ""

    @staticmethod
    def _normalize_submit_failure_reason_code(
        reason_text: str,
        summary_clean: str,
        *,
        last_remote_policy_error: str = "",
        default_code: str = "headless_cli_failed",
    ) -> str:
        fallback_code = default_code if _STRUCTURED_REASON_CODE_RE.fullmatch(str(default_code or "")) else "headless_cli_failed"
        if reason_text:
            if _STRUCTURED_REASON_CODE_RE.fullmatch(reason_text):
                return reason_text
            m = _REMOTE_POLICY_CODE_TOKEN_RE.search(reason_text)
            if m:
                return m.group(1)
            long_free_text = (
                len(reason_text) > 64
                or "\n" in reason_text
                or len(reason_text.split()) >= 10
            )
            if long_free_text and summary_clean:
                ms = _REMOTE_POLICY_CODE_TOKEN_RE.search(summary_clean)
                if ms:
                    return ms.group(1)
            if _REMOTE_ENV_BLOCK_RE.search(reason_text):
                return "remote_env_blocked"
            if _REMOTE_VERIFY_FAIL_RE.search(reason_text):
                return "remote_verify_failed"
            if long_free_text and last_remote_policy_error in _REMOTE_POLICY_EXCLUDE_CODES:
                return last_remote_policy_error
            return fallback_code
        if summary_clean:
            m = _REMOTE_POLICY_CODE_TOKEN_RE.search(summary_clean)
            if m:
                return m.group(1)
            if _REMOTE_ENV_BLOCK_RE.search(summary_clean):
                return "remote_env_blocked"
            if _REMOTE_VERIFY_FAIL_RE.search(summary_clean):
                return "remote_verify_failed"
        if last_remote_policy_error in _REMOTE_POLICY_EXCLUDE_CODES:
            return last_remote_policy_error
        return fallback_code

    def submit(
        self,
        dispatch_id: str,
        *,
        role: str,
        summary: str = "",
        passed: bool = True,
        reason: str = "",
        model: str = "",
        usage: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_model = sanitize_mcp_model(model)
        clean_usage = parse_mcp_usage(usage)
        lease = self._require_lease(dispatch_id, role)
        with lease.submit_lock:
            with self._lock:
                if self._leases.get(lease.dispatch_id) is not lease:
                    raise StoreError(
                        "mcp_lease_not_found",
                        f"未找到 MCP 领单租约: {lease.dispatch_id}",
                        status=404,
                    )
                expired_now = time.time() >= float(lease.lease_expires_at or 0.0)
                if not expired_now:
                    lease.submitting = True
            if expired_now:
                self._guard_not_drain_held(lease, settle_if_held=True)
                pending_usage_snapshot = lease.pending_usage_snapshot
                if isinstance(pending_usage_snapshot, dict):
                    self._settle_expired(lease, usage_snapshot=pending_usage_snapshot)
                else:
                    self._settle_expired(lease)
                raise StoreError("mcp_lease_expired", "MCP 领单租约已过期，无法交付", status=409)
            try:
                self._guard_not_drain_held(lease, settle_if_held=True)
                cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
                if cancel_state is True:
                    return self._settle_cancelled(lease)
                if cancel_state is None:
                    raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
                summary_raw = str(summary or "").strip()
                reason_raw = str(reason or "").strip()
                summary_clean = _redact_bounded(summary, _SUMMARY_MAX_CHARS)
                reason_full = _redact_bounded(reason, 2000)
                reason_text = _redact_bounded(reason_full, 240)
                with self._lock:
                    pending_verify_result = lease.pending_verify_result
                    pending_commit_result = lease.pending_commit_result
                    pending_usage_snapshot = lease.pending_usage_snapshot
                    last_policy_err = str(lease.last_remote_policy_error or "")
                replay_commit = (
                    dict(pending_commit_result)
                    if pending_commit_result is not None and lease.artifact_type == "code"
                    else None
                )
                replay_verify = (
                    pending_verify_result
                    if replay_commit is None and pending_verify_result is not None and lease.artifact_type == "code"
                    else None
                )
                if replay_commit is not None:
                    if not bool(passed):
                        raise StoreError(
                            "mcp_submit_replay_conflict",
                            "上次提交已完成代码提交待状态确认，不能以 passed=False 覆盖重放",
                            status=409,
                            details={"attemptCommitted": True},
                        )
                    call_summary = str(
                        replay_commit.get("summary")
                        if replay_commit.get("summary") is not None
                        else summary_clean
                    )
                    call_attempt_no = int(replay_commit["attempt_no"])
                    call_max_attempts = int(replay_commit["max_attempts"])
                    call_usage_snapshot = pending_usage_snapshot
                elif replay_verify is not None:
                    if not bool(passed):
                        raise StoreError(
                            "mcp_submit_replay_conflict",
                            "上次提交已完成验证待状态确认，不能以 passed=False 覆盖重放",
                            status=409,
                            details={"attemptCommitted": True},
                        )
                    call_summary = str(
                        replay_verify.get("summary")
                        if replay_verify.get("summary") is not None
                        else summary_clean
                    )
                    call_attempt_no = int(replay_verify["attempt_no"])
                    call_max_attempts = int(replay_verify["max_attempts"])
                    call_usage_snapshot = pending_usage_snapshot
                else:
                    call_summary = summary_clean
                    attempt_model = clean_model
                    attempt_usage = dict(clean_usage) if clean_usage is not None else None
                    with self._lock:
                        # Atomically replace per-attempt telemetry; never splice stale values across submits.
                        lease.actual_model = attempt_model
                        lease.reported_usage = dict(attempt_usage) if attempt_usage is not None else None
                    if not bool(passed):
                        fail_call_id = f"mcp:submit-{max(1, int(lease.submit_attempts or 0) + 1)}"
                        fail_usage_snap = self._build_usage_snapshot(
                            lease,
                            call_id=fail_call_id,
                            model=attempt_model,
                            reported_usage=attempt_usage,
                        )
                        rc = self._normalize_submit_failure_reason_code(
                            reason_raw[:2000] if reason_raw else reason_full,
                            redact_secrets_only(summary_raw[:_POLICY_SCAN_SUMMARY_MAX_CHARS]) if summary_raw else summary_clean,
                            last_remote_policy_error=last_policy_err,
                        )
                        conclusion = extract_first_line_conclusion(summary_clean or reason_text, max_chars=220) or "执行失败"
                        settled_fail = self._settle_failure(
                            lease,
                            reason_code=rc,
                            summary=summary_clean or _redact_bounded(reason_full, _SUMMARY_MAX_CHARS) or conclusion,
                            capture_handoff=True,
                            usage_snapshot=fail_usage_snap,
                        )
                        return self._settled_failure_response(
                            submit_attempt=int(lease.submit_attempts),
                            max_submit_attempts=int(lease.max_submit_attempts),
                            reason_code=rc,
                            conclusion=conclusion,
                            settled=settled_fail is not None,
                        )
                    with self._lock:
                        lease.submit_attempts += 1
                        lease.last_remote_policy_error = ""
                        call_attempt_no = int(lease.submit_attempts)
                        call_max_attempts = int(lease.max_submit_attempts)
                    call_usage_snapshot = self._build_usage_snapshot(
                        lease,
                        call_id=f"mcp:submit-{call_attempt_no}",
                        model=attempt_model,
                        reported_usage=attempt_usage,
                    )
                prev_phase = lease.phase
                lease.phase = "thinking"
                try:
                    if lease.artifact_type == "code":
                        return self._submit_code(
                            lease,
                            role=lease.role,
                            summary=call_summary,
                            attempt_no=call_attempt_no,
                            max_attempts=call_max_attempts,
                            usage_snapshot=call_usage_snapshot,
                            replay_verify=replay_verify,
                            replay_commit=replay_commit,
                        )
                    return self._submit_non_code(
                        lease,
                        role=lease.role,
                        summary=summary_clean,
                        attempt_no=call_attempt_no,
                        max_attempts=call_max_attempts,
                        usage_snapshot=call_usage_snapshot,
                    )
                except StoreError as exc:
                    if exc.code in ("mcp_state_unavailable", "isolated_verify_unavailable"):
                        attempt_committed = bool((exc.details or {}).get("attemptCommitted"))
                        drain_st = self._query_dispatch_drain_held(lease.dispatch_id)
                        cancel_st = self._query_dispatch_cancelled(lease.dispatch_id)
                        can_restore_phase = drain_st is False and cancel_st is False
                        with self._lock:
                            if can_restore_phase and self._leases.get(lease.dispatch_id) is lease:
                                if not attempt_committed:
                                    if lease.submit_attempts > 0:
                                        lease.submit_attempts -= 1
                                    lease.actual_model = ""
                                    lease.reported_usage = None
                                if lease.phase == "thinking":
                                    lease.phase = prev_phase
                    raise
            finally:
                with self._lock:
                    lease.submitting = False

    # ── Release / sweep / shutdown ───────────────────────────────────────────

    def release(self, dispatch_id: str, *, role: str, reason: str = "") -> dict[str, Any]:
        lease = self._require_lease(dispatch_id, role)
        with lease.submit_lock:
            with self._lock:
                if self._leases.get(lease.dispatch_id) is not lease:
                    raise StoreError(
                        "mcp_lease_not_found",
                        f"未找到 MCP 领单租约: {lease.dispatch_id}",
                        status=404,
                    )
                expired_now = time.time() >= float(lease.lease_expires_at or 0.0)
            if expired_now:
                self._guard_not_drain_held(lease, settle_if_held=True)
                self._settle_expired(lease)
                raise StoreError("mcp_lease_expired", "MCP 领单租约已过期，无法主动释放", status=409)
            self._guard_not_drain_held(lease, settle_if_held=True)
            cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_state is True:
                return self._settle_cancelled(lease)
            if cancel_state is None:
                raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
            with self._lock:
                last_policy_err = str(lease.last_remote_policy_error or "")
            reason_raw = str(reason or "").strip()
            reason_full = _redact_bounded(reason, 2000)
            summary = _redact_bounded(reason_full, _SUMMARY_MAX_CHARS) or "桌面端 MCP 主动释放卡片"
            rc = self._normalize_submit_failure_reason_code(
                reason_raw[:2000] if reason_raw else reason_full,
                summary if reason_raw else "",
                last_remote_policy_error=last_policy_err,
                default_code="mcp_worker_released",
            )
            settled_fail = self._settle_failure(
                lease,
                reason_code=rc,
                summary=summary,
                capture_handoff=True,
                clear_handoff=False,
            )
            resp: dict[str, Any] = {
                "ok": True,
                "accepted": False,
                "retryInPlace": False,
                "released": True,
                "settled": settled_fail is not None,
                "dispatchId": lease.dispatch_id,
                "role": lease.role,
                "reasonCode": rc,
            }
            if settled_fail is None:
                resp["settlementPending"] = True
            return resp

    def _sweep_pending_claim_verifications(self) -> int:
        now_mono = self._monotonic()
        with self._lock:
            candidates = [
                did for did, entry in self._pending_claim_verifications.items()
                if did not in self._verifying_claims
                and now_mono >= float(entry.get("next_retry_at") or 0.0)
            ]
        reclaimed = 0
        for did in candidates:
            now_mono = self._monotonic()
            with self._lock:
                entry = self._pending_claim_verifications.get(did)
                if (
                    entry is None
                    or did in self._verifying_claims
                    or now_mono < float(entry.get("next_retry_at") or 0.0)
                ):
                    continue
                self._verifying_claims.add(did)
                self._inflight_settlements = int(self._inflight_settlements or 0) + 1
            try:
                cancel_state = self._query_dispatch_cancelled(did)
                if cancel_state is None:
                    with self._lock:
                        cur = self._pending_claim_verifications.get(did)
                        if cur is not None:
                            cur["attempts"] = int(cur.get("attempts") or 0) + 1
                            cur["next_retry_at"] = self._monotonic() + self._next_retry_delay(cur["attempts"])
                    continue
                if cancel_state is True:
                    with self._lock:
                        popped = self._pending_claim_verifications.pop(did, None)
                    if popped is not None:
                        self._settle_cancelled(popped["lease"])
                        reclaimed += 1
                    continue
                expired = time.time() >= float(entry.get("expires_at") or 0.0)
                draining = self._is_draining_or_paused()
                if expired or draining:
                    with self._lock:
                        popped = self._pending_claim_verifications.pop(did, None)
                    if popped is not None:
                        requeue_summary = (
                            "未交付待核实领单已过期，已原子撤回队列"
                            if expired
                            else "排空换版前未交付的待核实领单已原子撤回队列"
                        )
                        self._requeue_undelivered_claim(popped["lease"], summary=requeue_summary)
                        reclaimed += 1
            finally:
                with self._lock:
                    self._verifying_claims.discard(did)
                    self._inflight_settlements = max(0, int(self._inflight_settlements or 0) - 1)
                if reclaimed:
                    self._notify_scheduler_state()
        return reclaimed

    def sweep_expired_leases(self) -> int:
        try:
            self.flush_pending_settlements()
        except Exception:
            pass
        reclaimed = 0
        try:
            reclaimed += self._sweep_pending_claim_verifications()
        except Exception:
            pass
        now = time.time()
        with self._lock:
            snapshot = list(self._leases.values())
        for lease in snapshot:
            cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_state is None:
                continue
            expired = now >= float(lease.lease_expires_at or 0.0)
            if cancel_state is False and not expired:
                continue
            if not lease.submit_lock.acquire(blocking=False):
                continue
            try:
                with self._lock:
                    if self._leases.get(lease.dispatch_id) is not lease:
                        continue
                state = self._query_dispatch_cancelled(lease.dispatch_id)
                if state is None:
                    continue
                held = self._query_dispatch_drain_held(lease.dispatch_id)
                if held is None:
                    continue
                if held is True:
                    self._settle_drain_held(lease, summary="隔离验证进程或容器排空未确认，已冻结现场")
                    reclaimed += 1
                    continue
                if state is True:
                    self._settle_cancelled(lease)
                    reclaimed += 1
                    continue
                if time.time() < float(lease.lease_expires_at or 0.0):
                    continue
                self._settle_expired(lease)
                reclaimed += 1
            except Exception:
                continue
            finally:
                lease.submit_lock.release()
        try:
            self._trigger_async_code_lease_sampling()
        except Exception:
            pass
        return reclaimed

    def shutdown_all(self) -> None:
        with self._lock:
            self._stopped = True
            pending_claims = list(self._pending_claim_verifications.items())
            self._pending_claim_verifications.clear()
        for _did, entry in pending_claims:
            try:
                self._requeue_undelivered_claim(
                    entry["lease"],
                    summary="守护进程停止，未交付的待核实领单已原子撤回队列",
                )
            except Exception:
                continue
        with self._lock:
            snapshot = list(self._leases.values())
        for lease in snapshot:
            acquired = False
            try:
                acquired = lease.submit_lock.acquire(blocking=False)
                if not acquired:
                    continue
                with self._lock:
                    if self._leases.get(lease.dispatch_id) is not lease:
                        continue
                held = self._query_dispatch_drain_held(lease.dispatch_id)
                if held is None:
                    continue
                if held is True:
                    self._settle_drain_held(lease, summary="守护进程停止，隔离验证排空未确认，已冻结现场")
                    continue
                self._settle_failure(
                    lease,
                    reason_code="headless_runner_interrupted",
                    summary="守护进程停止，MCP 领单租约已回收",
                    capture_handoff=True,
                )
            except Exception:
                continue
            finally:
                if acquired:
                    lease.submit_lock.release()
        try:
            self.flush_pending_usage_records()
        except Exception:
            pass

    # ── Jailed workspace tools for remote MCP pull workers ──────────────────

    def _require_active_lease_for_workspace(self, dispatch_id: str, role: str) -> tuple[McpLease, Path, list[str]]:
        lease = self._require_lease(dispatch_id, role)
        if time.time() >= float(lease.lease_expires_at or 0.0):
            if lease.submit_lock.acquire(blocking=False):
                try:
                    with self._lock:
                        still_live = self._leases.get(lease.dispatch_id) is lease
                    if still_live and time.time() >= float(lease.lease_expires_at or 0.0):
                        held_exp = self._query_dispatch_drain_held(lease.dispatch_id)
                        if held_exp is True:
                            self._settle_drain_held(lease, summary="隔离验证进程或容器排空未确认，已冻结现场")
                            raise StoreError(
                                "orphan_process_drain_unverified",
                                "旧执行容器或进程排空未确认，已冻结现场，无法访问工作区",
                                status=409,
                            )
                        if held_exp is None:
                            raise StoreError(
                                "mcp_state_unavailable",
                                "暂无法读取派发排空状态，请稍后重试",
                                status=503,
                            )
                        self._settle_expired(lease)
                finally:
                    lease.submit_lock.release()
            raise StoreError("mcp_lease_expired", "MCP 领单租约已过期，无法访问工作区", status=409)
        if lease.submitting:
            raise StoreError("mcp_lease_busy", "当前租约正在提交验收中，请稍后重试", status=409)
        self._guard_not_drain_held(lease, settle_if_held=False)
        cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
        if cancel_state is True:
            if lease.submit_lock.acquire(blocking=False):
                try:
                    with self._lock:
                        still_live = self._leases.get(lease.dispatch_id) is lease
                    if still_live:
                        held_c = self._query_dispatch_drain_held(lease.dispatch_id)
                        if held_c is True:
                            self._settle_drain_held(lease, summary="隔离验证进程或容器排空未确认，已冻结现场")
                            raise StoreError(
                                "orphan_process_drain_unverified",
                                "旧执行容器或进程排空未确认，已冻结现场，禁止回收工作区",
                                status=409,
                            )
                        if held_c is None:
                            raise StoreError(
                                "mcp_state_unavailable",
                                "暂无法读取派发排空状态，请稍后重试",
                                status=503,
                            )
                        self._settle_cancelled(lease)
                finally:
                    lease.submit_lock.release()
            raise StoreError("dispatch_cancelled", "任务已取消，已拒绝工作区操作", status=409)
        if cancel_state is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
        proj = lease.job.get("project") if isinstance(lease.job.get("project"), dict) else {}
        root_str = str(lease.worktree_path or proj.get("workspace_path") or "").strip()
        if not root_str:
            raise StoreError("workspace_unavailable", "当前租约无可用工作区路径", status=409)
        root_dir = Path(root_str)
        if not root_dir.is_dir():
            raise StoreError("workspace_unavailable", "工作区目录不存在或不可访问", status=409)
        allowed_paths = _json_list(lease.job.get("paths"), [])
        self._touch_role(lease.role)
        with self._lock:
            lease.last_heartbeat_at = time.time()
        return lease, root_dir, [str(p) for p in allowed_paths]

    def list_workspace_files(
        self,
        dispatch_id: str,
        *,
        role: str,
        subdir: str = "",
        max_entries: int = 200,
    ) -> dict[str, Any]:
        lease, root_dir, _allowed = self._require_active_lease_for_workspace(dispatch_id, role)
        try:
            limit = max(1, min(_WS_MAX_LIST_ENTRIES, _finite_int(max_entries, 200, code="invalid_max_entries", label="maxEntries")))
            rel_sub, target_dir = _resolve_jailed_relpath(root_dir, subdir, allow_empty=True, require_exists=True)
            if not target_dir.is_dir():
                raise StoreError("not_a_directory", f"路径不是目录: {rel_sub or '.'}", status=400)
            root_resolved = root_dir.resolve()
            files: list[str] = []
            truncated = False
            scanned = 0
            stack: list[Path] = [target_dir]
            while stack and not truncated:
                cur = stack.pop()
                remaining = _WS_MAX_SCAN_ENTRIES - scanned
                if remaining <= 0:
                    truncated = True
                    break
                raw_entries: list[os.DirEntry[str]] = []
                dir_truncated = False
                try:
                    with os.scandir(cur) as it:
                        for entry in it:
                            if len(raw_entries) >= remaining:
                                dir_truncated = True
                                break
                            raw_entries.append(entry)
                except OSError:
                    continue
                entries = sorted(raw_entries, key=lambda e: e.name.casefold())
                dirs_to_push: list[Path] = []
                for entry in entries:
                    scanned += 1
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
                        continue
                    epath = Path(entry.path)
                    try:
                        rel = epath.resolve(strict=False).relative_to(root_resolved).as_posix()
                    except ValueError:
                        continue
                    if _is_sensitive_workspace_path(rel):
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        if entry.name.casefold() in _WS_SKIP_DIRS:
                            continue
                        dirs_to_push.append(epath)
                    elif stat.S_ISREG(st.st_mode):
                        files.append(rel)
                        if len(files) >= limit:
                            truncated = True
                            break
                if dir_truncated:
                    truncated = True
                for d in reversed(dirs_to_push):
                    stack.append(d)
            files.sort()
            return {
                "ok": True,
                "rootMode": "worktree" if lease.worktree_path else "workspace_readonly",
                "subdir": rel_sub,
                "files": files,
                "truncated": truncated,
                "totalScanned": scanned,
            }
        except StoreError as exc:
            self._record_remote_policy_error(lease, exc.code)
            raise

    def read_workspace_file(
        self,
        dispatch_id: str,
        *,
        role: str,
        path: str,
        start_line: int = 1,
        end_line: int = 400,
    ) -> dict[str, Any]:
        lease, root_dir, _allowed = self._require_active_lease_for_workspace(dispatch_id, role)
        try:
            rel, full_path = _resolve_jailed_relpath(root_dir, path, allow_empty=False, require_exists=True)
            try:
                st = full_path.lstat()
            except OSError as exc:
                raise StoreError("file_not_found", f"无法读取文件: {rel}", status=404) from exc
            if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400) or not stat.S_ISREG(st.st_mode):
                raise StoreError("invalid_workspace_file", f"仅允许读取普通文件: {rel}", status=400)
            if st.st_size > _WS_MAX_READ_BYTES:
                raise StoreError("file_too_large", f"文件超过只读大小上限 (2 MiB): {rel}", status=413)
            raw = full_path.read_bytes()
            if b"\x00" in raw[:8192]:
                raise StoreError("binary_file_denied", f"不支持读取二进制文件: {rel}", status=415)
            text = raw.decode("utf-8", errors="replace")
            if text:
                bare_lines: list[str] = []
                eols: list[str] = []
                pos = 0
                for m in re.finditer(r"\r\n|\r|\n", text):
                    bare_lines.append(text[pos : m.start()])
                    eols.append(m.group(0))
                    pos = m.end()
                if pos < len(text):
                    bare_lines.append(text[pos:])
                    eols.append("")
                redacted_doc, ambig = _redact_document_checked(
                    "\n".join(bare_lines),
                    suffix=Path(rel).suffix.lower(),
                )
                redacted_bare = redacted_doc.split("\n")
                if ambig or len(redacted_bare) != len(bare_lines):
                    raise StoreError(
                        "ambiguous_redaction_denied",
                        f"文件包含无法安全判定边界的敏感上下文，已拒绝远程读取: {rel}",
                        status=403,
                    )
                lines = [f"{rb}{eol}" for rb, eol in zip(redacted_bare, eols)]
            else:
                lines = []
            total = len(lines)
            s_line = max(1, _finite_int(start_line, 1, code="invalid_start_line", label="startLine"))
            e_line = max(s_line, _finite_int(end_line, 400, code="invalid_end_line", label="endLine"))
            e_line = min(e_line, s_line + _WS_MAX_READ_LINES - 1, max(1, total))
            selected = lines[s_line - 1 : e_line] if total else []
            out_parts: list[str] = []
            used = 0
            truncated = e_line < total
            actual_end = s_line - 1
            for idx, line in enumerate(selected, start=s_line):
                lb = len(line.encode("utf-8"))
                if used + lb > _WS_MAX_OUTPUT_BYTES:
                    remaining_bytes = _WS_MAX_OUTPUT_BYTES - used
                    if remaining_bytes > 0 and not out_parts:
                        chunk = line.encode("utf-8")[:remaining_bytes].decode("utf-8", errors="ignore")
                        out_parts.append(chunk)
                        used += len(chunk.encode("utf-8"))
                        actual_end = idx
                    truncated = True
                    break
                out_parts.append(line)
                used += lb
                actual_end = idx
            content = "".join(out_parts)
            if len(content.encode("utf-8")) > _WS_MAX_OUTPUT_BYTES:
                content = content.encode("utf-8")[:_WS_MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore")
                truncated = True
            self._clear_remote_policy_error(lease)
            return {
                "ok": True,
                "path": rel,
                "startLine": s_line if total else 0,
                "endLine": actual_end if total else 0,
                "totalLines": total,
                "truncated": truncated,
                "content": content,
                "contentSha256": hashlib.sha256(raw).hexdigest(),
            }
        except StoreError as exc:
            self._record_remote_policy_error(lease, exc.code)
            raise

    def read_workspace_files_batch(
        self,
        dispatch_id: str,
        *,
        role: str,
        items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        lease, _, _ = self._require_active_lease_for_workspace(dispatch_id, role)
        if (
            not isinstance(items, list)
            or not (1 <= len(items) <= 16)
            or any(not isinstance(item, dict) for item in items)
        ):
            raise StoreError("invalid_batch_items", "items 必须为 1..16 条字典组成的列表", status=400)
        budget_limit = 128 * 1024
        used_bytes = 0
        any_budget_exceeded = False
        first_policy_error = ""
        results: list[dict[str, Any]] = []
        for item in items:
            raw_path = item.get("path")
            if any_budget_exceeded or used_bytes >= budget_limit:
                any_budget_exceeded = True
                results.append({
                    "ok": False,
                    "path": raw_path,
                    "error": "batch_budget_exceeded",
                    "message": "批量读取累计内容已达到 128 KiB 预算上限，后续条目已跳过",
                })
                continue
            try:
                res = self.read_workspace_file(
                    dispatch_id,
                    role=role,
                    path=raw_path,  # type: ignore[arg-type]
                    start_line=item.get("start_line", item.get("startLine", 1)),
                    end_line=item.get("end_line", item.get("endLine", 400)),
                )
            except StoreError as exc:
                if not first_policy_error and exc.code in _REMOTE_POLICY_EXCLUDE_CODES:
                    first_policy_error = exc.code
                results.append({
                    "ok": False,
                    "path": raw_path,
                    "error": exc.code,
                    "message": exc.message,
                })
                continue
            content_bytes = len(str(res.get("content") or "").encode("utf-8"))
            if used_bytes + content_bytes > budget_limit:
                any_budget_exceeded = True
                results.append({
                    "ok": False,
                    "path": raw_path,
                    "error": "batch_budget_exceeded",
                    "message": "读取该文件将超出批量 128 KiB 内容预算上限",
                })
                continue
            used_bytes += content_bytes
            results.append(res)
        if first_policy_error:
            self._record_remote_policy_error(lease, first_policy_error)
        return {
            "ok": True,
            "count": len(results),
            "truncated": any_budget_exceeded,
            "items": results,
        }

    def edit_workspace_file(
        self,
        dispatch_id: str,
        *,
        role: str,
        path: str,
        mode: str = "replace",
        target: str | None = None,
        replacement: str | None = None,
        content: str | None = None,
        expected_count: int = 1,
        expected_hash: str | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        op_key: str | None = None
        if operation_id is not None:
            if not isinstance(operation_id, str):
                raise StoreError("invalid_operation_id", "operation_id 必须为长度 1..128 的非空字符串", status=400)
            op_key = operation_id.strip()
            if not op_key or len(op_key) > 128:
                raise StoreError("invalid_operation_id", "operation_id 必须为长度 1..128 的非空字符串", status=400)
        if expected_hash is not None:
            if not isinstance(expected_hash, str) or not (
                expected_hash == "absent" or re.fullmatch(r"[0-9a-fA-F]{64}", expected_hash)
            ):
                raise StoreError("invalid_expected_hash", 'expected_hash 必须为 64 位 hex 或字面量 "absent"', status=400)
        lease, root_dir, allowed_paths = self._require_active_lease_for_workspace(dispatch_id, role)
        try:
            if lease.artifact_type != "code" or not lease.worktree_path:
                raise StoreError("readonly_artifact_write_denied", "仅 code 工作树租约允许修改文件", status=403)
            if self._requires_isolated_verify(lease.role, lease.job):
                self._require_isolated_verify_ready(_json_list(lease.job.get("verifyCommands"), []))
            if not isinstance(mode, str):
                raise StoreError("invalid_edit_mode", "mode 必须为字符串 'replace' 或 'write'", status=400)
            clean_mode = mode.strip().lower()
            if clean_mode not in ("replace", "write"):
                raise StoreError("invalid_edit_mode", f"不支持的编辑模式: {clean_mode}", status=400)
            rel, full_path = _resolve_jailed_relpath(root_dir, path, allow_empty=False, require_exists=(clean_mode == "replace"))
            if not _path_within_allowed(rel, allowed_paths):
                raise StoreError("out_of_scope_path", f"路径超出本卡批准写域: {rel}", status=403)
            def _encode_utf8_strict(text: str, label: str) -> bytes:
                try:
                    return text.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise StoreError("invalid_utf8_text", f"{label} 包含非法 UTF-8 字符", status=400) from exc

            if clean_mode == "write":
                if not isinstance(content, str):
                    raise StoreError("missing_content", "write 模式必须显式提供字符串类型的 content", status=400)
                payload_text = content
                payload_bytes = _encode_utf8_strict(payload_text, "content")
            else:
                if not isinstance(target, str) or len(target) == 0:
                    raise StoreError("empty_target", "replace 模式必须提供非空字符串 target", status=400)
                if not isinstance(replacement, str):
                    raise StoreError("missing_replacement", "replace 模式必须显式提供字符串类型的 replacement", status=400)
                if len(_encode_utf8_strict(target, "target")) > _WS_MAX_EDIT_BYTES:
                    raise StoreError("edit_payload_too_large", "target 超过大小上限 (512 KiB)", status=413)
                if type(expected_count) is not int or expected_count < 0:
                    raise StoreError("invalid_expected_count", "expectedCount 必须为 >= 0 的整数", status=400)
                payload_text = replacement
                payload_bytes = _encode_utf8_strict(payload_text, "replacement")
            if len(payload_bytes) > _WS_MAX_EDIT_BYTES:
                raise StoreError("edit_payload_too_large", "写入内容超过大小上限 (512 KiB)", status=413)
            req_fp = hashlib.sha256(
                json.dumps(
                    [
                        rel,
                        clean_mode,
                        target,
                        replacement,
                        content,
                        expected_count,
                        expected_hash.lower() if expected_hash else None,
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            if not lease.submit_lock.acquire(blocking=False):
                raise StoreError("mcp_lease_busy", "当前租约正忙（提交或验证中），请稍后重试", status=409)
            try:
                # Re-verify lease still live and uncancelled under submit_lock.
                with self._lock:
                    if self._leases.get(lease.dispatch_id) is not lease:
                        raise StoreError("mcp_lease_not_found", "MCP 租约已释放或结束", status=404)
                    if lease.pending_verify_result is not None or lease.pending_commit_result is not None:
                        raise StoreError(
                            "mcp_submit_replay_pending",
                            "上次提交已完成验证或代码提交但状态待确认，请先重试 submit 完成结算后再编辑",
                            status=409,
                        )
                    if time.time() >= float(lease.lease_expires_at or 0.0):
                        raise StoreError("mcp_lease_expired", "MCP 领单租约已过期", status=409)
                cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
                if cancel_state is True:
                    raise StoreError("dispatch_cancelled", "任务已取消，已拒绝写入", status=409)
                if cancel_state is None:
                    raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，已拒绝写入", status=503)
                self._guard_not_drain_held(lease, settle_if_held=False)
                if op_key is not None and op_key in lease.completed_edit_ops:
                    cached = lease.completed_edit_ops[op_key]
                    if cached.get("fingerprint") != req_fp:
                        raise StoreError(
                            "operation_id_conflict",
                            f"operation_id 已被不同编辑请求使用: {op_key}",
                            status=409,
                            details={"operationId": op_key},
                        )
                    replay = dict(cached.get("response") or {})
                    replay["idempotentReplay"] = True
                    return replay
                if _has_link_or_reparse_in_tree(root_dir, rel):
                    raise StoreError("symlink_path_denied", f"禁止写入符号链接或重解析点路径: {rel}", status=403)
                existing_mode: int | None = None
                orig_bytes: bytes | None = None
                exists_now = full_path.exists() or full_path.is_symlink()
                if clean_mode == "replace":
                    try:
                        st = full_path.lstat()
                    except OSError as exc:
                        raise StoreError("file_not_found", f"无法读取文件: {rel}", status=404) from exc
                    if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400) or not stat.S_ISREG(st.st_mode):
                        raise StoreError("invalid_workspace_file", f"仅允许编辑普通文件: {rel}", status=400)
                    if st.st_size > _WS_MAX_EDIT_FILE_BYTES:
                        raise StoreError("file_too_large", f"目标文件超过编辑上限 (2 MiB): {rel}", status=413)
                    existing_mode = stat.S_IMODE(st.st_mode)
                    orig_bytes = full_path.read_bytes()
                elif expected_hash is not None and exists_now:
                    try:
                        st_cur = full_path.lstat()
                    except OSError as exc:
                        raise StoreError("file_not_found", f"无法读取文件: {rel}", status=404) from exc
                    if (
                        stat.S_ISLNK(st_cur.st_mode)
                        or bool(getattr(st_cur, "st_file_attributes", 0) & 0x400)
                        or not stat.S_ISREG(st_cur.st_mode)
                    ):
                        raise StoreError("invalid_workspace_file", f"目标路径不是普通文件: {rel}", status=400)
                    if st_cur.st_size > _WS_MAX_EDIT_FILE_BYTES:
                        raise StoreError("file_too_large", f"目标文件超过编辑上限 (2 MiB): {rel}", status=413)
                    orig_bytes = full_path.read_bytes()
                if expected_hash is not None:
                    actual_hash: str | None = (
                        hashlib.sha256(orig_bytes).hexdigest() if orig_bytes is not None else None
                    )
                    if expected_hash == "absent":
                        expected_label = "absent"
                        hash_matched = actual_hash is None
                    else:
                        expected_label = expected_hash.lower()
                        hash_matched = actual_hash is not None and actual_hash == expected_label
                    if not hash_matched:
                        raise StoreError(
                            "file_hash_mismatch",
                            f"文件当前哈希与预期不一致，已拒绝写入: {rel}",
                            status=409,
                            details={"expectedHash": expected_label, "actualHash": actual_hash},
                        )
                if clean_mode == "replace":
                    assert isinstance(target, str) and isinstance(replacement, str)
                    assert orig_bytes is not None
                    try:
                        orig = orig_bytes.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise StoreError("non_utf8_file_denied", f"目标文件不是有效 UTF-8 文本: {rel}", status=415) from exc
                    count = orig.count(target)
                    if count == 0:
                        raise StoreError("target_not_found", f"在 {rel} 中未找到匹配的 target", status=409)
                    exp = int(expected_count)
                    if exp > 0 and count != exp:
                        raise StoreError(
                            "target_ambiguous",
                            f"在 {rel} 中匹配到 {count} 处 target（期望 {exp} 处）",
                            status=409,
                            details={"matchCount": count, "expectedCount": exp},
                        )
                    replace_n = exp if exp > 0 else count
                    delta_bytes = (len(payload_bytes) - len(_encode_utf8_strict(target, "target"))) * replace_n
                    if delta_bytes > _WS_MAX_EDIT_BYTES:
                        raise StoreError("edit_payload_too_large", "单次编辑净增长超过上限 (512 KiB)", status=413)
                    projected_bytes = len(orig_bytes) + delta_bytes
                    if projected_bytes > _WS_MAX_EDIT_FILE_BYTES:
                        raise StoreError("edit_payload_too_large", "修改后文件超过上限 (2 MiB)", status=413)
                    new_text = orig.replace(target, replacement, replace_n)
                else:
                    assert isinstance(content, str)
                    new_text = content
                    if exists_now:
                        st_ex = full_path.lstat()
                        if stat.S_ISLNK(st_ex.st_mode) or bool(getattr(st_ex, "st_file_attributes", 0) & 0x400):
                            raise StoreError("symlink_path_denied", f"禁止覆盖符号链接或重解析点: {rel}", status=403)
                        if not stat.S_ISREG(st_ex.st_mode):
                            raise StoreError("invalid_workspace_file", f"目标路径不是普通文件: {rel}", status=400)
                        existing_mode = stat.S_IMODE(st_ex.st_mode)
                    # Create missing parent directories step-by-step without traversing symlinks/reparse points.
                    cur_dir = root_dir
                    for part in rel.split("/")[:-1]:
                        cur_dir = cur_dir / part
                        if cur_dir.exists() or cur_dir.is_symlink():
                            st_d = cur_dir.lstat()
                            if stat.S_ISLNK(st_d.st_mode) or bool(getattr(st_d, "st_file_attributes", 0) & 0x400) or not stat.S_ISDIR(st_d.st_mode):
                                raise StoreError("symlink_path_denied", f"父目录非法或为符号链接: {rel}", status=403)
                        else:
                            cur_dir.mkdir(exist_ok=True)
                    full_path = root_dir.joinpath(*rel.split("/"))
                new_bytes = _encode_utf8_strict(new_text, "content")
                max_final_bytes = _WS_MAX_EDIT_FILE_BYTES if clean_mode == "replace" else _WS_MAX_EDIT_BYTES
                if len(new_bytes) > max_final_bytes:
                    limit_label = "2 MiB" if clean_mode == "replace" else "512 KiB"
                    raise StoreError("edit_payload_too_large", f"修改后文件超过上限 ({limit_label})", status=413)
                fd, tmp_name = tempfile.mkstemp(prefix=".teamup-edit-", dir=str(full_path.parent))
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(new_bytes)
                        handle.flush()
                    if clean_mode == "write" and expected_hash == "absent":
                        try:
                            os.link(tmp_name, full_path)
                        except FileExistsError as exc:
                            raise StoreError(
                                "file_hash_mismatch",
                                f"目标文件在写入前已被创建，不满足 absent 条件: {rel}",
                                status=409,
                                details={"expectedHash": "absent", "actualHash": None},
                            ) from exc
                    else:
                        if existing_mode is not None:
                            try:
                                os.chmod(tmp_name, existing_mode)
                            except OSError:
                                pass
                        os.replace(tmp_name, full_path)
                finally:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                now = time.time()
                with self._lock:
                    lease.last_fs_progress_at = now
                    lease.last_heartbeat_at = now
                    lease.last_remote_policy_error = ""
                    lease.phase = "editing"
                result = {
                    "ok": True,
                    "path": rel,
                    "mode": clean_mode,
                    "bytesWritten": len(new_bytes),
                    "lineCount": len(new_text.splitlines()),
                    "contentSha256": hashlib.sha256(new_bytes).hexdigest(),
                }
                if op_key is not None:
                    lease.completed_edit_ops[op_key] = {
                        "fingerprint": req_fp,
                        "response": dict(result),
                    }
                    while len(lease.completed_edit_ops) > 256:
                        oldest_key = next(iter(lease.completed_edit_ops))
                        lease.completed_edit_ops.pop(oldest_key, None)
                return result
            finally:
                lease.submit_lock.release()
        except StoreError as exc:
            self._record_remote_policy_error(lease, exc.code)
            raise

    def run_workspace_verify(self, dispatch_id: str, *, role: str) -> dict[str, Any]:
        lease, _root_dir, _allowed = self._require_active_lease_for_workspace(dispatch_id, role)
        if lease.artifact_type != "code" or lease.handle is None:
            raise StoreError("verify_requires_code_worktree", "仅 code 工作树租约允许运行预设验证命令", status=403)
        commands = _json_list(lease.job.get("verifyCommands"), [])
        python_paths = [str(p) for p in _json_list(lease.job.get("verifyPythonPath"), [])]
        if not commands:
            return {
                "ok": True,
                "passed": True,
                "skipped": True,
                "reason": "no_verify_commands",
                "checks": [],
                "verifyFailure": None,
            }
        if not lease.submit_lock.acquire(blocking=False):
            raise StoreError("mcp_lease_busy", "当前租约正忙（提交或验证中），请稍后重试", status=409)
        prev_phase = lease.phase
        try:
            with self._lock:
                if self._leases.get(lease.dispatch_id) is not lease:
                    raise StoreError("mcp_lease_not_found", "MCP 租约已释放或结束", status=404)
                now_before = time.time()
                cap_before = (lease.created_at if lease.created_at > 0 else now_before) + _LEASE_EXTEND_CAP_SEC
                expired_before = now_before >= float(lease.lease_expires_at or 0.0) or now_before >= cap_before
                if not expired_before:
                    prev_phase = lease.phase
                    lease.phase = "verifying"
            if expired_before:
                self._settle_expired_if_eligible(lease, reason="MCP 领单租约已过期")
            self._guard_not_drain_held(lease, settle_if_held=True)
            cancel_before = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_before is True:
                raise StoreError("dispatch_cancelled", "任务已取消，已中止验证", status=409)
            if cancel_before is None:
                raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，已中止验证", status=503)
            if self._requires_isolated_verify(lease.role, lease.job):
                self._require_isolated_verify_ready(commands)
            verify_timeout = self._prepare_verify_lease_budget(lease)
            try:
                vres = self._run_verify(
                    lease.handle,
                    commands,
                    python_paths,
                    lease=lease,
                    total_timeout_override=verify_timeout,
                )
            except JobDrainUnverified as exc:
                pending_meta = getattr(exc, "pending_meta", None)
                if not isinstance(pending_meta, dict) or not pending_meta:
                    pending_meta = {"procDrainUnverified": True, "drainHeld": True}
                self._settle_drain_held(
                    lease,
                    summary=f"隔离验证子进程排空未确认，已冻结现场：{exc}",
                    proc_meta=dict(pending_meta),
                )
                raise StoreError(
                    "orphan_process_drain_unverified",
                    "隔离验证进程或容器排空未确认，已冻结现场并阻断继续操作",
                    status=409,
                ) from exc
            except JobLaunchUnstarted as exc:
                if self._requires_isolated_verify(lease.role, lease.job):
                    raise StoreError(
                        "isolated_verify_unavailable",
                        f"隔离验证容器未启动，请稍后重试: {exc}",
                        status=503,
                    ) from exc
                raise
            except StoreError as exc:
                if exc.code == "orphan_process_drain_unverified":
                    self._settle_drain_held(lease, summary=str(exc))
                raise
            vrc = str(getattr(vres, "reason_code", "") or "")
            drain_held_after = self._query_dispatch_drain_held(lease.dispatch_id)
            if vrc == "orphan_process_drain_unverified" or drain_held_after is True:
                vf_drain = _sanitize_verify_failure(
                    getattr(vres, "failure", None),
                    fallback_reason="orphan_process_drain_unverified",
                )
                self._settle_drain_held(
                    lease,
                    summary=self._verify_conclusion("orphan_process_drain_unverified", vf_drain),
                    verify_failure=vf_drain,
                    proc_meta=getattr(vres, "pending_proc_meta", None),
                )
                raise StoreError(
                    "orphan_process_drain_unverified",
                    "隔离验证容器排空未确认，已冻结现场并阻断继续操作",
                    status=409,
                )
            if drain_held_after is None:
                raise StoreError("mcp_state_unavailable", "暂无法读取派发排空状态，请稍后重试", status=503)
            cancel_after = self._query_dispatch_cancelled(lease.dispatch_id)
            if vrc == "task_cancelled" or cancel_after is True:
                raise StoreError("dispatch_cancelled", "任务已取消", status=409)
            if vrc == "mcp_state_unavailable" or cancel_after is None:
                raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
            if vrc == "isolated_verify_unavailable":
                if time.time() >= float(lease.lease_expires_at or 0.0):
                    self._settle_expired_if_eligible(lease, reason="MCP 领单租约已过期，无法继续重试验证")
                vf_raw = getattr(vres, "failure", None)
                vf_check = vf_raw.get("checkName") if isinstance(vf_raw, dict) else ""
                if vf_check == "isolated-docker-slot":
                    msg = "Docker 隔离验证槽位正忙，请稍后重试"
                elif vf_check == "isolated-snapshot-verify":
                    msg = "隔离快照基线校验基础设施暂不可用，请稍后重试"
                else:
                    msg = "Docker 隔离验证运行时不可用，请稍后重试"
                raise StoreError("isolated_verify_unavailable", msg, status=503)
            passed = bool(getattr(vres, "ok", False))
            passed_count = int(getattr(vres, "passed_count", 0) or 0)
            total_count = int(getattr(vres, "total_count", len(commands)) or 0)
            reason_code = str(getattr(vres, "reason_code", "") or "")
            vf = None
            checks_out: list[dict[str, Any]] = []
            if not passed:
                vf = _sanitize_verify_failure(getattr(vres, "failure", None), fallback_reason=reason_code or "verification failed")
                checks_out.append({
                    "name": str(vf.get("checkName") or "verify"),
                    "ok": False,
                    "exitCode": vf.get("exitCode"),
                    "outputPreview": str(vf.get("outputPreview") or ""),
                })
            with self._lock:
                lease.last_heartbeat_at = time.time()
                lease.last_remote_policy_error = ""
                lease.phase = "editing" if not passed else "ready"
            return {
                "ok": True,
                "passed": passed,
                "skipped": False,
                "passedCount": passed_count,
                "totalCount": total_count,
                "reasonCode": reason_code,
                "checks": checks_out,
                "verifyFailure": vf,
            }
        except BaseException as exc:
            held_now = self._query_dispatch_drain_held(lease.dispatch_id)
            if held_now is True:
                if not isinstance(exc, StoreError) or exc.code != "orphan_process_drain_unverified":
                    self._settle_drain_held(lease, summary=f"隔离验证异常后检测到排空未确认，已冻结现场：{exc}")
                raise
            now_exc = time.time()
            cap_exc = (lease.created_at if lease.created_at > 0 else now_exc) + _LEASE_EXTEND_CAP_SEC
            if (
                held_now is False
                and isinstance(exc, StoreError)
                and exc.code == "isolated_verify_unavailable"
                and (now_exc >= float(lease.lease_expires_at or 0.0) or now_exc >= cap_exc)
            ):
                self._settle_expired_if_eligible(lease, reason="MCP 领单租约已过期，无法继续重试验证")
            if held_now is False:
                with self._lock:
                    if self._leases.get(lease.dispatch_id) is lease and lease.phase == "verifying":
                        lease.phase = prev_phase
            raise
        finally:
            lease.submit_lock.release()


def preflight_remote_card(
    repo_path: Path | str,
    *,
    role: str,
    paths: Sequence[str],
    verify_commands: Sequence[Any] | None = None,
    verify_checker: Callable[..., Any] | None = None,
    check_verify_when_empty: bool = False,
) -> dict[str, Any]:
    """Run pre-dispatch static & isolated-verify readiness checks for remote pull roles."""
    norm_role = str(role or "").strip().lower()
    if norm_role not in REMOTE_ISOLATED_VERIFY_ROLES:
        return {
            "ok": True,
            "role": str(role or ""),
            "blockers": [],
            "warnings": [],
            "requiredImages": [],
            "needsGit": False,
        }

    root = Path(repo_path)
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    def _is_sensitive_pattern(raw_pat: str) -> bool:
        if _is_sensitive_workspace_path(raw_pat):
            return True
        clean = _strip_dot_slash(raw_pat).replace("\\", "/")
        parts = [p.rstrip(". ").casefold() for p in clean.split("/") if p and p != "."]
        if not parts:
            return False
        if any(p.strip("*?") in _WS_SENSITIVE_DIRS for p in parts):
            return True
        base = parts[-1]
        base_stripped = base.rstrip("*?")
        if base_stripped in _WS_SENSITIVE_NAMES:
            return True
        if base.startswith(_WS_SENSITIVE_PREFIXES) or base_stripped.startswith(_WS_SENSITIVE_PREFIXES):
            return True
        if base.endswith(_WS_SENSITIVE_SUFFIXES):
            return True
        return False

    for raw_p in paths or ():
        raw_orig = str(raw_p or "")
        if any(ch in raw_orig for ch in ("\n", "\r", "\t", "\x00")) or re.search(r"[\x00-\x1f\x7f]", raw_orig):
            blockers.append({
                "code": "path_outside_workspace",
                "path": repr(raw_orig)[:120],
                "message": "文件路径包含非法控制字符",
            })
            continue
        raw_str = raw_orig.strip().replace("\\", "/")
        if not raw_str:
            continue
        rel_hint = _strip_dot_slash(raw_str).rstrip("/") or raw_str
        if raw_str.startswith("/") or re.match(r"^[A-Za-z]:", raw_str):
            blockers.append({
                "code": "path_outside_workspace",
                "path": rel_hint,
                "message": f"禁止使用绝对路径或盘符路径: {rel_hint}",
            })
            continue
        raw_parts = [p for p in _strip_dot_slash(raw_str).rstrip("/").split("/") if p and p != "."]
        if ".." in raw_parts:
            blockers.append({
                "code": "path_outside_workspace",
                "path": rel_hint,
                "message": f"禁止使用父目录穿越路径 (..): {rel_hint}",
            })
            continue
        if _is_sensitive_pattern(raw_str):
            blockers.append({
                "code": "sensitive_path_denied",
                "path": rel_hint,
                "message": f"敏感路径禁止远程端读取: {rel_hint}",
            })
            continue
        if raw_str.endswith("/") or "*" in raw_str or "?" in raw_str:
            continue
        try:
            rel_clean, full_path = _resolve_jailed_relpath(
                root,
                raw_str,
                allow_empty=False,
                require_exists=False,
            )
        except StoreError as exc:
            if exc.code == "sensitive_path_denied":
                blockers.append({
                    "code": "sensitive_path_denied",
                    "path": rel_hint,
                    "message": f"敏感路径禁止远程端读取: {rel_hint}",
                })
            else:
                blockers.append({
                    "code": exc.code,
                    "path": rel_hint,
                    "message": str(exc),
                })
            continue

        if not os.path.lexists(full_path):
            continue
        try:
            st = full_path.lstat()
        except OSError as exc:
            blockers.append({
                "code": "invalid_workspace_path",
                "path": rel_clean,
                "message": f"无法读取文件元数据: {rel_clean} ({exc})",
            })
            continue
        if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
            blockers.append({
                "code": "symlink_path_denied",
                "path": rel_clean,
                "message": f"禁止访问符号链接或重解析点路径: {rel_clean}",
            })
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > _WS_MAX_READ_BYTES:
            blockers.append({
                "code": "file_too_large",
                "path": rel_clean,
                "message": f"文件超过只读大小上限 ({_WS_MAX_READ_BYTES} bytes): {rel_clean}",
            })
            continue
        try:
            raw_bytes = full_path.read_bytes()
        except OSError as exc:
            blockers.append({
                "code": "invalid_workspace_path",
                "path": rel_clean,
                "message": f"无法读取文件内容: {rel_clean} ({exc})",
            })
            continue
        if b"\x00" in raw_bytes[:8192]:
            blockers.append({
                "code": "binary_file_denied",
                "path": rel_clean,
                "message": f"不支持远程读取二进制文件: {rel_clean}",
            })
            continue
        text = raw_bytes.decode("utf-8", errors="replace")
        if text:
            bare_lines: list[str] = []
            pos = 0
            for m in re.finditer(r"\r\n|\r|\n", text):
                bare_lines.append(text[pos : m.start()])
                pos = m.end()
            if pos < len(text):
                bare_lines.append(text[pos:])
            redacted_doc, ambig = _redact_document_checked(
                "\n".join(bare_lines),
                suffix=Path(rel_clean).suffix.lower(),
            )
            redacted_bare = redacted_doc.split("\n")
            if ambig or len(redacted_bare) != len(bare_lines):
                blockers.append({
                    "code": "ambiguous_redaction_denied",
                    "path": rel_clean,
                    "message": f"文件触发模糊脱敏拦截，geminiweb 无法读取: {rel_clean}",
                })

    if verify_commands is None:
        cmds_list: list[Any] = []
    elif isinstance(verify_commands, str):
        cmds_list = [verify_commands] if verify_commands.strip() else []
    elif isinstance(verify_commands, (bytes, bytearray)):
        decoded_cmd = verify_commands.decode("utf-8", errors="replace")
        cmds_list = [decoded_cmd] if decoded_cmd.strip() else []
    elif isinstance(verify_commands, Sequence):
        cmds_list = list(verify_commands)
    else:
        cmds_list = []

    needs_git = commands_need_git_binary(cmds_list)
    node_needs_git = commands_have_node_git_requirement(cmds_list)
    should_check_verify = bool(cmds_list) or bool(check_verify_when_empty)
    images: list[str] = []
    image_config_error = ""
    if should_check_verify:
        try:
            images = required_docker_verify_images(cmds_list)
        except ValueError as exc:
            exc_text = str(exc)
            matched_env = next(
                (
                    name for name in (
                        "TEAMUP_DOCKER_VERIFY_IMAGE",
                        "TEAMUP_DOCKER_NODE_VERIFY_IMAGE",
                        "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE",
                    )
                    if f"invalid {name}" in exc_text
                ),
                "",
            )
            image_config_error = (
                f"invalid {matched_env}: disallowed image reference format"
                if matched_env
                else "docker verify image configuration is invalid"
            )

    if node_needs_git:
        warnings.append({
            "code": "node_git_verify_unsupported",
            "images": images,
            "message": "Node 验收命令标记了 requiresGit=True，但默认 Node 隔离镜像 (node:22-slim) 不含 git；如需在 Node 验收中使用 git，请配置含 git 的 TEAMUP_DOCKER_NODE_VERIFY_IMAGE 或拆分 git 验收命令",
        })

    if image_config_error:
        blockers.append({
            "code": "git_verify_image_unavailable" if needs_git else "isolated_verify_unavailable",
            "images": images,
            "message": image_config_error,
        })
    elif should_check_verify and verify_checker is not None:
        chk_ok, chk_reason = call_isolated_verify_checker(
            verify_checker,
            cmds_list,
        )
        if not chk_ok:
            blockers.append({
                "code": "git_verify_image_unavailable" if needs_git else "isolated_verify_unavailable",
                "images": images,
                "message": chk_reason or "隔离验证镜像不可用",
            })
    elif needs_git and not node_needs_git:
        warnings.append({
            "code": "requires_git_verify_image",
            "images": images,
            "message": "验收命令依赖 git，需确保已准备含 git 的 Python 隔离镜像",
        })

    return {
        "ok": not blockers,
        "role": norm_role,
        "blockers": blockers,
        "warnings": warnings,
        "requiredImages": images,
        "needsGit": needs_git,
    }
