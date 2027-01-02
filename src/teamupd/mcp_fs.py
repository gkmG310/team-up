"""Workspace sandbox path and fingerprint helpers extracted from the MCP bridge."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any

from .runtime import _has_link_or_reparse_in_tree, _strip_dot_slash
from .store import StoreError


_WS_SENSITIVE_DIRS = frozenset((".git", ".aws", ".ssh", ".githooks", ".husky", ".venv", "venv", "node_modules"))
_WS_WRITE_PROTECTED_DIRS = frozenset((".venv", "venv", "node_modules"))
_WS_SENSITIVE_NAMES = frozenset((
    "cli-session.json", "remote-mcp-auth.json", ".env", ".npmrc", ".pypirc", "credentials.json",
))
_WS_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm", ".db", ".db-wal", ".db-shm")
_WS_SENSITIVE_PREFIXES = (".env.", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "teamup.db")
_WIN_RESERVED_DEVICE_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])$", re.IGNORECASE)


_FP_SKIP_DIRS = frozenset((".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"))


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


def _is_write_protected_workspace_path(rel: str) -> bool:
    """Block remote writes into virtualenvs and dependency trees (prevents executable hijack)."""
    clean = _strip_dot_slash(str(rel or "")).replace("\\", "/")
    parts = [p.rstrip(". ").casefold() for p in clean.split("/") if p and p != "."]
    return any(p in _WS_WRITE_PROTECTED_DIRS for p in parts)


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
        stem = part.split(".", 1)[0].rstrip(" ")
        if _WIN_RESERVED_DEVICE_RE.fullmatch(stem):
            raise StoreError("invalid_workspace_path", f"禁止使用 Windows 保留设备名路径: {part}", status=403)
    rel_clean = "/".join(parts)
    if _is_sensitive_workspace_path(rel_clean):
        raise StoreError("sensitive_path_denied", f"禁止访问敏感文件或目录: {rel_clean}", status=403)
    root_resolved = root_dir.resolve()
    if _has_link_or_reparse_in_tree(root_resolved, rel_clean):
        raise StoreError("symlink_path_denied", f"禁止访问符号链接或重解析点路径: {rel_clean}", status=403)
    full_path = root_resolved.joinpath(*parts)
    if os.path.lexists(full_path):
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
        canon_rel = full_resolved.relative_to(root_resolved).as_posix()
        if canon_rel in ("", "."):
            if allow_empty:
                return "", root_resolved
            raise StoreError("invalid_workspace_path", "文件路径不能为空", status=400)
        if _is_sensitive_workspace_path(canon_rel):
            raise StoreError("sensitive_path_denied", f"禁止访问敏感文件或目录: {canon_rel}", status=403)
        if canon_rel != rel_clean and _has_link_or_reparse_in_tree(root_resolved, canon_rel):
            raise StoreError("symlink_path_denied", f"禁止访问符号链接或重解析点路径: {canon_rel}", status=403)
        return canon_rel, root_dir.joinpath(*canon_rel.split("/"))
    # Check deepest existing ancestor stays within root_resolved and canonicalize 8.3/alias prefixes.
    probe = full_path.parent
    while not os.path.lexists(probe):
        if probe == probe.parent:
            break
        probe = probe.parent
    if probe != root_resolved:
        try:
            st_probe = probe.lstat()
        except OSError as exc:
            raise StoreError("invalid_workspace_path", f"无法读取父目录元数据: {rel_clean}", status=400) from exc
        if stat.S_ISLNK(st_probe.st_mode) or bool(getattr(st_probe, "st_file_attributes", 0) & 0x400):
            raise StoreError("symlink_path_denied", f"禁止访问符号链接或重解析点路径: {rel_clean}", status=403)
    try:
        probe_resolved = probe.resolve(strict=True)
    except OSError as exc:
        raise StoreError("invalid_workspace_path", f"无法解析父目录: {rel_clean}", status=400) from exc
    if not probe_resolved.is_relative_to(root_resolved):
        raise StoreError("path_outside_workspace", f"路径超出工作区范围: {rel_clean}", status=403)
    probe_rel_parts = tuple(p for p in probe_resolved.relative_to(root_resolved).parts if p and p != ".")
    if probe_rel_parts:
        probe_rel = "/".join(probe_rel_parts)
        if _is_sensitive_workspace_path(probe_rel):
            raise StoreError("sensitive_path_denied", f"禁止访问敏感文件或目录: {probe_rel}", status=403)
    tail_parts = full_path.relative_to(probe).parts
    canon_parts = (*probe_rel_parts, *tail_parts)
    canon_rel = "/".join(canon_parts)
    if _is_sensitive_workspace_path(canon_rel):
        raise StoreError("sensitive_path_denied", f"禁止访问敏感文件或目录: {canon_rel}", status=403)
    if canon_rel != rel_clean and _has_link_or_reparse_in_tree(root_resolved, canon_rel):
        raise StoreError("symlink_path_denied", f"禁止访问符号链接或重解析点路径: {canon_rel}", status=403)
    if require_exists:
        raise StoreError("file_not_found", f"未找到文件: {canon_rel}", status=404)
    return canon_rel, root_dir.joinpath(*canon_parts)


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
                opener = getattr(sys.modules.get("teamupd.mcp_bridge"), "open", open)
                with opener(full, "rb") as fh:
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
