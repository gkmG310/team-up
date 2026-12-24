"""Run bounded, allowlisted checks against a sealed candidate commit.

Declarations are read exclusively from the frozen base. The supported YAML
form is the versioned hook list documented by the equivalent JSON schema.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
import sys
from threading import Thread
import time
from time import monotonic
from typing import Any
import unicodedata

from teamupd.env_sync import windows_no_window_kwargs

from .attempt_worktree import _git


_CONFIGS = ("teamup-hooks.json", "orca.yaml")
_COMMANDS = {"git-diff-check", "json-syntax", "python-syntax"}
_SUFFIXES = {"json-syntax": ".json", "python-syntax": ".py"}
_MAX_CONFIG_BYTES = 4096
_MAX_BLOB_BYTES = 1024 * 1024
_MAX_BATCH_BYTES = 2 * _MAX_BLOB_BYTES
_MAX_FILES = 32
_BUDGET_SECONDS = 5
_DEFAULT_SECONDS = 3
_OID = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_TREE_ENTRY = re.compile(rb"100(?:644|755) blob ([a-f0-9]{40}|[a-f0-9]{64}) +([0-9]{1,16})\t(.+)")
_SYNTAX_CHECK = """
import json
import sys
import warnings

def nonfinite(_):
    raise ValueError()

warnings.simplefilter("ignore")
while header := sys.stdin.buffer.read(4):
    source = sys.stdin.buffer.read(int.from_bytes(header, "big")).decode("utf-8-sig")
    if sys.argv[1] == "json-syntax":
        json.loads(source, parse_constant=nonfinite)
    else:
        compile(source, "<verification input>", "exec", dont_inherit=True)
"""


class VerifyHookError(ValueError):
    """An error with a fixed, safe coordinator-facing reason code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate field")
        value[key] = item
    return value


def _nonfinite(_token):
    raise ValueError("nonfinite JSON number")


def _yaml(text: str) -> dict:
    lines = [line.rstrip(" ") for line in text.splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    if lines[:2] != ["version: 1", "hooks:"]:
        raise ValueError("invalid versioned hook list")
    entries = []
    for line in lines[2:]:
        command = re.fullmatch(r"  - command: ([a-z-]+)", line)
        timeout = re.fullmatch(r"    timeoutSeconds: ([1-5])", line)
        if command:
            entries.append({"command": command[1]})
        elif timeout and entries and "timeoutSeconds" not in entries[-1]:
            entries[-1]["timeoutSeconds"] = int(timeout[1])
        else:
            raise ValueError("unsupported YAML hook syntax")
    return {"version": 1, "hooks": entries}


def _declarations(raw: bytes, name: str) -> list[tuple[str, int]]:
    text = raw.decode("utf-8-sig")
    value = (_yaml(text) if name == "orca.yaml" else
             json.loads(text, object_pairs_hook=_unique, parse_constant=_nonfinite))
    if (not isinstance(value, dict) or set(value) != {"version", "hooks"}
            or type(value["version"]) is not int or value["version"] != 1
            or not isinstance(value["hooks"], list) or not 1 <= len(value["hooks"]) <= len(_COMMANDS)):
        raise ValueError("invalid hook config")
    result = []
    seen = set()
    for item in value["hooks"]:
        if not isinstance(item, dict) or not {"command"} <= item.keys() <= {"command", "timeoutSeconds"}:
            raise ValueError("invalid hook declaration")
        command = item["command"]
        timeout = item.get("timeoutSeconds", _DEFAULT_SECONDS)
        if (not isinstance(command, str) or command not in _COMMANDS or command in seen
                or type(timeout) is not int or not 1 <= timeout <= _BUDGET_SECONDS):
            raise ValueError("unsupported hook declaration")
        seen.add(command)
        result.append((command, timeout))
    return result


def _read_git(repo: Path, deadline: float, code: str, *args: str,
              limit: int, data: bytes | None = None) -> bytes:
    try:
        result = _git(repo, *args, output_limit=limit, deadline=deadline, data=data)
    except (OSError, ValueError):
        if monotonic() >= deadline:
            raise VerifyHookError("verify_hook_timeout") from None
        raise VerifyHookError(code) from None
    if monotonic() >= deadline:
        raise VerifyHookError("verify_hook_timeout")
    return result


def _tree_files(repo: Path, commit: str, names: list[str], deadline: float,
                code: str) -> dict[str, tuple[bytes, int]]:
    output = _read_git(repo, deadline, code, "ls-tree", "--full-tree", "-l", "-z",
                       commit, "--", *names, limit=24 * 1024)
    if output and not output.endswith(b"\x00"):
        raise VerifyHookError(code)
    result = {}
    try:
        for entry in output.split(b"\x00")[:-1]:
            match = _TREE_ENTRY.fullmatch(entry)
            if match is None or len(match[1]) != len(commit):
                raise ValueError("unexpected tree entry")
            name = match[3].decode("utf-8")
            if name not in names or name in result:
                raise ValueError("unexpected file")
            result[name] = (match[1], int(match[2]))
    except (UnicodeError, ValueError):
        raise VerifyHookError(code) from None
    return result


def _load_config(repo: Path, base: str, deadline: float) -> list[tuple[str, int]]:
    code = "verify_hook_config_invalid"
    declarations = _tree_files(repo, base, list(_CONFIGS), deadline, code)
    if not declarations:
        return []
    raw_blobs: dict[str, bytes] = {}
    for name, (oid, size) in declarations.items():
        limit = _MAX_DECL_CONFIG_BYTES if name == "orca.yaml" else _MAX_CONFIG_BYTES
        if not 1 <= size <= limit:
            raise VerifyHookError(code)
        raw = _read_git(repo, deadline, code, "cat-file", "blob", oid.decode("ascii"), limit=size)
        if len(raw) != size:
            raise VerifyHookError(code)
        raw_blobs[name] = raw

    if "orca.yaml" in raw_blobs:
        _, is_decl_orca = _parse_declarative_payload(raw_blobs["orca.yaml"], "orca.yaml", None)
        if is_decl_orca:
            raw_blobs.pop("orca.yaml")
            if not raw_blobs:
                return []

    if len(raw_blobs) != 1:
        raise VerifyHookError(code)
    name, raw = next(iter(raw_blobs.items()))
    if name == "teamup-hooks.json" and len(raw) > _MAX_CONFIG_BYTES:
        raise VerifyHookError(code)
    try:
        return _declarations(raw, name)
    except (UnicodeError, ValueError, RecursionError):
        raise VerifyHookError(code) from None


def _syntax_blobs(repo: Path, commit: str, changed: list[str], suffix: str,
                  deadline: float, code: str) -> list[bytes]:
    names = [name for name in changed if name.casefold().endswith(suffix)]
    if not names:
        return []
    if len(names) > _MAX_FILES:
        raise VerifyHookError(code)
    for name in names:
        path = PurePosixPath(name)
        if (len(name.encode("utf-8")) > 512 or not path.parts or path.is_absolute()
                or path.as_posix() != name or re.search(r'[:\\*?\[\x00-\x1f\x7f]', name)
                or any(part.casefold() in (".", "..", ".git") for part in path.parts)):
            raise VerifyHookError(code)
    # Only inspect exact changed paths. A missing path was deleted in this commit.
    files = _tree_files(repo, commit, names, deadline, code)
    blobs = dict(files.values())
    if not blobs:
        return []
    if max(blobs.values()) > _MAX_BLOB_BYTES or sum(blobs.values()) > _MAX_BATCH_BYTES:
        raise VerifyHookError(code)
    wire = _read_git(repo, deadline, code, "cat-file", "--batch",
                     data=b"\n".join(blobs) + b"\n",
                     limit=sum(blobs.values()) + 96 * len(blobs))
    offset = 0
    values = []
    for oid, size in blobs.items():
        header = oid + b" blob " + str(size).encode("ascii") + b"\n"
        end = offset + len(header) + size
        if not wire.startswith(header, offset) or wire[end:end + 1] != b"\n":
            raise VerifyHookError(code)
        values.append(wire[offset + len(header):end])
        offset = end + 1
    if offset != len(wire):
        raise VerifyHookError(code)
    return values


def _check_syntax(repo: Path, command: str, blobs: list[bytes], deadline: float, code: str) -> None:
    if not blobs:
        return
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise VerifyHookError("verify_hook_timeout")
    payload = b"".join(len(blob).to_bytes(4, "big") + blob for blob in blobs)
    py_exe = (shutil.which("python3") or shutil.which("python") or sys.executable) if getattr(sys, "frozen", False) else sys.executable
    try:
        result = subprocess.run(
            [py_exe, "-I", "-S", "-B", "-c", _SYNTAX_CHECK, command],
            cwd=repo, input=payload, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=remaining, check=False,
            **windows_no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        raise VerifyHookError("verify_hook_timeout") from None
    except OSError:
        raise VerifyHookError(code) from None
    if result.returncode:
        raise VerifyHookError(code)


def verify_handback(repo: Path, base: str, commit: str, changed: list[str]) -> dict | None:
    """Return a fixed result, or reject the handback before its branch ref moves."""
    if (not _OID.fullmatch(base) or not _OID.fullmatch(commit) or len(base) != len(commit)):
        raise VerifyHookError("verify_hook_config_invalid")
    deadline = monotonic() + _BUDGET_SECONDS
    hooks = _load_config(repo, base, deadline)
    if not hooks:
        return None
    code = "verify_hook_failed"
    checked = 0
    for command, timeout in hooks:
        limit = min(deadline, monotonic() + timeout)
        if command == "git-diff-check":
            _read_git(repo, limit, code, "diff", "--check", "--no-ext-diff", "--no-textconv",
                      base, commit, "--", limit=4096)
        else:
            blobs = _syntax_blobs(repo, commit, changed, _SUFFIXES[command], limit, code)
            _check_syntax(repo, command, blobs, limit, code)
        if monotonic() >= limit:
            raise VerifyHookError("verify_hook_timeout")
        checked += 1
    return {"state": "passed", "checked": checked}


# --- P1-2 Declarative Verification Hooks (worktree_root) ---

MAX_OUTPUT_BYTES = 16 * 1024
DEFAULT_TIMEOUT_SEC = 30.0
MAX_TIMEOUT_SEC = 300.0
_MAX_DECL_CONFIG_BYTES = 64 * 1024
_MAX_DECL_CHECKS = 32
_DECLARATIVE_CONFIGS = ("teamup-verify.json", "teamup-verify.yaml", "orca.yaml")
_DECL_CHECK_KEYS = frozenset({"name", "command", "timeout_sec", "timeoutSeconds", "required", "cwd"})
_REPARSE_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

ALLOWED_EXECUTABLES = frozenset({
    "python", "python.exe",
    "python3", "python3.exe",
    "pytest", "pytest.exe",
    "node", "node.exe",
    "git", "git.exe",
    "ruff", "ruff.exe",
    "mypy", "mypy.exe",
    "flake8", "flake8.exe",
    "cargo", "cargo.exe",
    "go", "go.exe",
})

SHELL_INTERPRETERS = frozenset({
    "cmd", "cmd.exe",
    "powershell", "powershell.exe",
    "pwsh", "pwsh.exe",
    "bash", "bash.exe",
    "sh", "sh.exe",
    "zsh", "zsh.exe",
    "fish", "dash", "ksh", "csh", "tcsh",
    "wscript", "wscript.exe",
    "cscript", "cscript.exe",
    "mshta", "mshta.exe",
})


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    if hasattr(os.path, "isjunction") and os.path.isjunction(path):
        return True
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_FLAG)


def _validate_worktree_root(worktree_root: str | Path) -> Path:
    if not isinstance(worktree_root, (str, Path)):
        raise VerifyHookError("verify_hook_config_invalid")
    raw_str = str(worktree_root)
    if not raw_str.strip() or "\x00" in raw_str:
        raise VerifyHookError("verify_hook_config_invalid")
    raw = Path(worktree_root)
    if ".." in raw.parts:
        raise VerifyHookError("verify_hook_config_invalid")
    if not raw.exists():
        raise VerifyHookError("verify_hook_config_invalid")
    for ancestor in (*reversed(raw.parents), raw):
        if _is_reparse_or_symlink(ancestor):
            raise VerifyHookError("verify_hook_config_invalid")
    try:
        st = raw.lstat()
    except OSError as exc:
        raise VerifyHookError("verify_hook_config_invalid") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise VerifyHookError("verify_hook_config_invalid")
    return raw.resolve(strict=True)


def _validate_contained_path(root: Path, candidate: str | Path, *, expect_dir: bool) -> Path:
    if not isinstance(candidate, (str, Path)):
        raise VerifyHookError("verify_hook_config_invalid")
    raw_str = str(candidate)
    if not raw_str.strip() or "\x00" in raw_str:
        raise VerifyHookError("verify_hook_config_invalid")
    cand = Path(candidate)
    if ".." in cand.parts:
        raise VerifyHookError("verify_hook_config_invalid")
    if cand.is_absolute():
        try:
            rel = cand.relative_to(root)
        except ValueError:
            # Also handle un-resolved prefix matching resolved root when no symlinks are involved.
            try:
                rel = cand.resolve(strict=False).relative_to(root)
            except ValueError as exc:
                raise VerifyHookError("verify_hook_config_invalid") from exc
            if _is_reparse_or_symlink(cand):
                raise VerifyHookError("verify_hook_config_invalid")
    else:
        rel = cand
    cur = root
    for part in rel.parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            raise VerifyHookError("verify_hook_config_invalid")
    if not cur.exists():
        raise VerifyHookError("verify_hook_config_invalid")
    resolved = cur.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise VerifyHookError("verify_hook_config_invalid")
    try:
        st = cur.lstat()
    except OSError as exc:
        raise VerifyHookError("verify_hook_config_invalid") from exc
    if expect_dir:
        if not stat.S_ISDIR(st.st_mode):
            raise VerifyHookError("verify_hook_config_invalid")
    else:
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise VerifyHookError("verify_hook_config_invalid")
    return resolved


def _strip_yaml_comment(line: str) -> str:
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote == '"':
            escaped = True
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "#" and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx].rstrip()
    return line.rstrip()


def _parse_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if val[0] == '"' and val[-1] == '"' and len(val) >= 2:
        try:
            parsed = json.loads(val)
        except ValueError as exc:
            raise ValueError("invalid double-quoted YAML scalar") from exc
        if not isinstance(parsed, str):
            raise ValueError("expected string")
        return parsed
    if val[0] == "'" and val[-1] == "'" and len(val) >= 2:
        return val[1:-1].replace("''", "'")
    if val.startswith(("[", "{", "&", "*", "!")):
        raise ValueError("unsupported YAML scalar syntax")
    lower = val.casefold()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if re.fullmatch(r"[+-]?[0-9]+", val):
        return int(val)
    if re.fullmatch(r"[+-]?(?:[0-9]+\.[0-9]*|\.[0-9]+)", val):
        num = float(val)
        if not math.isfinite(num):
            raise ValueError("nonfinite float")
        return num
    return val


def _parse_yaml_flow_list(raw: str) -> list[str]:
    text = raw.strip()
    if not (text.startswith("[") and text.endswith("]")):
        raise ValueError("invalid flow list")
    inner = text[1:-1].strip()
    if not inner:
        return []
    items: list[str] = []
    cur: list[str] = []
    in_quote: str | None = None
    escaped = False
    for ch in inner:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quote == '"':
            cur.append(ch)
            escaped = True
            continue
        if in_quote is not None:
            cur.append(ch)
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            cur.append(ch)
        elif ch == ",":
            token = "".join(cur).strip()
            if not token:
                raise ValueError("empty flow list item")
            parsed = _parse_yaml_scalar(token)
            if not isinstance(parsed, str):
                raise ValueError("command items must be strings")
            items.append(parsed)
            cur = []
        else:
            cur.append(ch)
    if in_quote is not None:
        raise ValueError("unclosed quote in flow list")
    tail = "".join(cur).strip()
    if tail:
        parsed = _parse_yaml_scalar(tail)
        if not isinstance(parsed, str):
            raise ValueError("command items must be strings")
        items.append(parsed)
    return items


def _parse_declarative_yaml(text: str) -> dict[str, Any]:
    raw_lines: list[tuple[int, str]] = []
    for raw in text.splitlines():
        if "\t" in raw[: len(raw) - len(raw.lstrip(" \t"))]:
            raise ValueError("tabs are not allowed in YAML indentation")
        cleaned = _strip_yaml_comment(raw)
        if not cleaned.strip() or cleaned.strip() == "---":
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        raw_lines.append((indent, cleaned.lstrip(" ")))
    if not raw_lines:
        raise ValueError("empty YAML config")

    top: dict[str, Any] = {}
    idx = 0
    while idx < len(raw_lines):
        indent, line = raw_lines[idx]
        if indent != 0 or ":" not in line:
            raise ValueError("expected top-level mapping key")
        key, rest = line.split(":", 1)
        key = key.strip()
        rest = rest.strip()
        if key in top:
            raise ValueError(f"duplicate top-level key: {key}")
        if key == "version":
            top["version"] = _parse_yaml_scalar(rest)
            idx += 1
            continue
        if key == "hooks" and not rest:
            # Allow existing verify_handback orca.yaml to be recognized without colliding with checks:.
            top["hooks"] = []
            idx += 1
            while idx < len(raw_lines) and raw_lines[idx][0] > 0:
                idx += 1
            continue
        if key != "checks":
            raise ValueError(f"unsupported top-level key: {key}")
        if rest == "[]":
            top["checks"] = []
            idx += 1
            continue
        if rest:
            raise ValueError("checks must be a YAML sequence")
        idx += 1
        checks: list[dict[str, Any]] = []
        seq_indent: int | None = None
        while idx < len(raw_lines):
            c_indent, c_line = raw_lines[idx]
            if c_indent == 0:
                break
            if seq_indent is None:
                if not c_line.startswith("- "):
                    raise ValueError("expected sequence item under checks")
                seq_indent = c_indent
            if c_indent != seq_indent or not c_line.startswith("- "):
                raise ValueError("invalid check item indentation")
            entry: dict[str, Any] = {}
            first_kv = c_line[2:].strip()
            item_indent: int | None = None
            idx += 1

            def _assign_field(kv_line: str, cur_idx: int) -> int:
                if ":" not in kv_line:
                    raise ValueError("expected key: value inside check")
                f_key, f_rest = kv_line.split(":", 1)
                f_key = f_key.strip()
                f_rest = f_rest.strip()
                if f_key in entry:
                    raise ValueError(f"duplicate field {f_key}")
                if f_key == "command":
                    if f_rest.startswith("["):
                        entry["command"] = _parse_yaml_flow_list(f_rest)
                        return cur_idx
                    if f_rest:
                        raise ValueError("command must be a list")
                    cmd_items: list[str] = []
                    cmd_indent: int | None = None
                    min_indent = item_indent if item_indent is not None else seq_indent + 1
                    while cur_idx < len(raw_lines):
                        n_indent, n_line = raw_lines[cur_idx]
                        if n_indent < min_indent or not n_line.startswith("- "):
                            break
                        if cmd_indent is None:
                            cmd_indent = n_indent
                        elif n_indent != cmd_indent:
                            raise ValueError("inconsistent command list indentation")
                        parsed_arg = _parse_yaml_scalar(n_line[2:].strip())
                        if not isinstance(parsed_arg, str):
                            raise ValueError("command item must be string")
                        cmd_items.append(parsed_arg)
                        cur_idx += 1
                    entry["command"] = cmd_items
                    return cur_idx
                entry[f_key] = _parse_yaml_scalar(f_rest)
                return cur_idx

            if first_kv:
                idx = _assign_field(first_kv, idx)
            while idx < len(raw_lines):
                f_indent, f_line = raw_lines[idx]
                if f_indent <= seq_indent:
                    break
                if item_indent is None:
                    item_indent = f_indent
                elif f_indent != item_indent:
                    raise ValueError("inconsistent field indentation")
                idx = _assign_field(f_line, idx + 1)
            checks.append(entry)
        top["checks"] = checks
    return top


def _normalize_exe_set(items: Iterable[str] | None) -> frozenset[str]:
    if items is None:
        return frozenset()
    out: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise VerifyHookError("verify_hook_config_invalid")
        base = PurePosixPath(item.strip().replace("\\", "/")).name.casefold()
        if not base:
            raise VerifyHookError("verify_hook_config_invalid")
        out.add(base)
    return frozenset(out)


def _validate_command(
    command: Any,
    root: Path | None,
    *,
    allowed_executables: Iterable[str] | None = None,
) -> list[str]:
    if not isinstance(command, list) or not command:
        raise VerifyHookError("verify_hook_config_invalid")
    cleaned: list[str] = []
    for arg in command:
        if not isinstance(arg, str) or "\x00" in arg:
            raise VerifyHookError("verify_hook_config_invalid")
        cleaned.append(arg)
    exe = cleaned[0]
    if not exe.strip():
        raise VerifyHookError("verify_hook_config_invalid")

    injected = _normalize_exe_set(allowed_executables)
    effective_allowlist = ALLOWED_EXECUTABLES | injected
    basename = PurePosixPath(exe.replace("\\", "/")).name.casefold()
    if not basename:
        raise VerifyHookError("verify_hook_config_invalid")
    if basename in SHELL_INTERPRETERS and basename not in injected:
        raise VerifyHookError("verify_hook_config_invalid")
    if basename not in effective_allowlist:
        raise VerifyHookError("verify_hook_config_invalid")

    if "/" in exe or "\\" in exe or ":" in exe:
        exe_path = Path(exe)
        if not exe_path.is_absolute() or ".." in exe_path.parts:
            raise VerifyHookError("verify_hook_config_invalid")
        if root is not None:
            try:
                if exe_path.resolve(strict=False).is_relative_to(root):
                    raise VerifyHookError("verify_hook_config_invalid")
            except OSError as exc:
                raise VerifyHookError("verify_hook_config_invalid") from exc
    return cleaned


def _validate_check_entry(
    raw: Any,
    root: Path | None,
    *,
    allowed_executables: Iterable[str] | None = None,
    default_timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise VerifyHookError("verify_hook_config_invalid")
    if not set(raw.keys()) <= _DECL_CHECK_KEYS:
        raise VerifyHookError("verify_hook_config_invalid")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120 or any(ord(ch) < 32 for ch in name):
        raise VerifyHookError("verify_hook_config_invalid")
    if "timeout_sec" in raw and "timeoutSeconds" in raw:
        raise VerifyHookError("verify_hook_config_invalid")
    timeout_val = raw.get("timeout_sec", raw.get("timeoutSeconds", default_timeout_sec))
    if (
        isinstance(timeout_val, bool)
        or not isinstance(timeout_val, (int, float))
        or not math.isfinite(timeout_val)
        or not 0 < float(timeout_val) <= MAX_TIMEOUT_SEC
    ):
        raise VerifyHookError("verify_hook_config_invalid")
    required = raw.get("required", True)
    if not isinstance(required, bool):
        raise VerifyHookError("verify_hook_config_invalid")
    cwd_raw = raw.get("cwd")
    if root is None:
        if cwd_raw is not None:
            if not isinstance(cwd_raw, str) or not cwd_raw.strip() or "\x00" in cwd_raw:
                raise VerifyHookError("verify_hook_config_invalid")
            cand = Path(cwd_raw)
            if cand.is_absolute() or cand.drive or cand.root or ".." in cand.parts:
                raise VerifyHookError("verify_hook_config_invalid")
        check_cwd: Path | None = None
        cwd_rel: str | None = cwd_raw.strip() if isinstance(cwd_raw, str) else None
    else:
        check_cwd = root if cwd_raw is None else _validate_contained_path(root, cwd_raw, expect_dir=True)
        cwd_rel = cwd_raw.strip() if isinstance(cwd_raw, str) else None
    cmd = _validate_command(raw.get("command"), root, allowed_executables=allowed_executables)
    return {
        "name": name.strip(),
        "command": cmd,
        "timeout_sec": float(timeout_val),
        "required": required,
        "cwd": check_cwd,
        "cwd_rel": cwd_rel,
    }


def _parse_declarative_payload(
    raw: bytes,
    filename: str,
    root: Path | None,
    *,
    allowed_executables: Iterable[str] | None = None,
    default_timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[list[dict[str, Any]], bool]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise VerifyHookError("verify_hook_config_invalid") from exc
    is_yaml = filename.casefold().endswith((".yaml", ".yml"))
    try:
        data = (
            _parse_declarative_yaml(text)
            if is_yaml
            else json.loads(text, object_pairs_hook=_unique, parse_constant=_nonfinite)
        )
    except (ValueError, RecursionError) as exc:
        raise VerifyHookError("verify_hook_config_invalid") from exc
    if not isinstance(data, dict):
        raise VerifyHookError("verify_hook_config_invalid")
    if "version" in data and (type(data["version"]) is not int or data["version"] != 1):
        raise VerifyHookError("verify_hook_config_invalid")
    if "checks" not in data:
        if filename.casefold() == "orca.yaml" and "hooks" in data and set(data.keys()) <= {"version", "hooks"}:
            return [], False
        raise VerifyHookError("verify_hook_config_invalid")
    if not set(data.keys()) <= {"version", "checks"}:
        raise VerifyHookError("verify_hook_config_invalid")
    raw_checks = data["checks"]
    if not isinstance(raw_checks, list) or len(raw_checks) > _MAX_DECL_CHECKS:
        raise VerifyHookError("verify_hook_config_invalid")
    seen_names: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for entry in raw_checks:
        check = _validate_check_entry(
            entry,
            root,
            allowed_executables=allowed_executables,
            default_timeout_sec=default_timeout_sec,
        )
        if check["name"] in seen_names:
            raise VerifyHookError("verify_hook_config_invalid")
        seen_names.add(check["name"])
        normalized.append(check)
    return normalized, True


def load_verify_hooks(
    worktree_root: str | Path,
    *,
    config_path: str | Path | None = None,
    allowed_executables: Iterable[str] | None = None,
    default_timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> list[dict[str, Any]]:
    """Load and validate declarative verification checks from worktree_root."""
    root = _validate_worktree_root(worktree_root)
    if config_path is not None:
        resolved = _validate_contained_path(root, config_path, expect_dir=False)
        if resolved.stat().st_size > _MAX_DECL_CONFIG_BYTES:
            raise VerifyHookError("verify_hook_config_invalid")
        checks, has_checks = _parse_declarative_payload(
            resolved.read_bytes(),
            resolved.name,
            root,
            allowed_executables=allowed_executables,
            default_timeout_sec=default_timeout_sec,
        )
        if not has_checks:
            raise VerifyHookError("verify_hook_config_invalid")
        return checks

    present: list[tuple[str, Path]] = []
    for name in _DECLARATIVE_CONFIGS:
        candidate = root / name
        if os.path.lexists(candidate):
            resolved = _validate_contained_path(root, candidate, expect_dir=False)
            if resolved.stat().st_size > _MAX_DECL_CONFIG_BYTES:
                raise VerifyHookError("verify_hook_config_invalid")
            present.append((name, resolved))
    if not present:
        return []

    parsed_configs: list[tuple[str, list[dict[str, Any]]]] = []
    for name, resolved in present:
        checks, has_checks = _parse_declarative_payload(
            resolved.read_bytes(),
            name,
            root,
            allowed_executables=allowed_executables,
            default_timeout_sec=default_timeout_sec,
        )
        if has_checks:
            parsed_configs.append((name, checks))

    if len(parsed_configs) > 1:
        raise VerifyHookError("verify_hook_config_invalid")
    return parsed_configs[0][1] if parsed_configs else []


def _trim_incomplete_utf8_tail(data: bytes) -> bytes:
    """Drop an incomplete trailing UTF-8 sequence so decoding does not emit U+FFFD."""
    end = len(data)
    for back in range(1, min(4, end) + 1):
        b = data[end - back]
        if b < 0x80:
            return data
        if (b & 0xE0) == 0xC0:
            return data if back >= 2 else data[: end - back]
        if (b & 0xF0) == 0xE0:
            return data if back >= 3 else data[: end - back]
        if (b & 0xF8) == 0xF0:
            return data if back >= 4 else data[: end - back]
        if (b & 0xC0) != 0x80:
            return data
    return data


def _truncate_utf8_preview(raw_bytes: bytes, max_output_bytes: int, *, truncated: bool) -> str:
    marker_bytes = b"\n...[truncated]" if (truncated and max_output_bytes > 16) else b""
    avail = max(0, max_output_bytes - len(marker_bytes))
    prefix_bytes = raw_bytes[:avail]
    if len(raw_bytes) > avail:
        prefix_bytes = _trim_incomplete_utf8_tail(prefix_bytes)
    else:
        prefix_bytes = _trim_incomplete_utf8_tail(prefix_bytes)
    prefix_str = prefix_bytes.decode("utf-8", errors="replace").replace("\x00", "")
    marker_str = marker_bytes.decode("ascii")
    while prefix_str and len((prefix_str + marker_str).encode("utf-8")) > max_output_bytes:
        prefix_str = prefix_str[:-1]
    result = prefix_str + marker_str
    while result and len(result.encode("utf-8")) > max_output_bytes:
        result = result[:-1]
    return result


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
                **windows_no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def trusted_node_executable() -> Path:
    import shutil
    from .attempt_worktree import _plain

    if os.name != "nt":
        found = shutil.which("node")
        if found:
            return Path(found)
        raise VerifyHookError("native_verifier_tool_unavailable")
    programs = os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles")
    node = Path(programs) / "nodejs" / "node.exe" if programs else Path("")
    if not node.is_file():
        found = shutil.which("node")
        if found:
            node = Path(found)
    try:
        _plain(node, directory=False)
    except (OSError, ValueError):
        raise VerifyHookError("native_verifier_tool_unavailable") from None
    return node


def _run_bounded_check(
    check: Mapping[str, Any],
    *,
    max_output_bytes: int,
    worktree_root: Path | None = None,
    deadline_mono: float | None = None,
    cancelled: Any = None,
    windows_runner=None,
) -> dict[str, Any]:
    name = check["name"]
    cmd = list(check["command"])
    cwd = check["cwd"]
    timeout_sec = float(check["timeout_sec"])
    required = bool(check["required"])

    if callable(cancelled) and cancelled():
        msg = "cancelled".encode("utf-8")
        return {
            "name": name,
            "ok": False,
            "required": required,
            "exitCode": None,
            "timedOut": False,
            "cancelled": True,
            "outputPreview": _truncate_utf8_preview(msg, max_output_bytes, truncated=len(msg) > max_output_bytes),
        }

    eff_timeout = timeout_sec
    if deadline_mono is not None:
        rem = float(deadline_mono) - monotonic()
        if rem < 0.05:
            msg = "lease_budget_expired".encode("utf-8")
            return {
                "name": name,
                "ok": False,
                "required": required,
                "exitCode": None,
                "timedOut": True,
                "cancelled": False,
                "outputPreview": _truncate_utf8_preview(msg, max_output_bytes, truncated=len(msg) > max_output_bytes),
            }
        eff_timeout = min(eff_timeout, rem)

    timed_out = False
    was_cancelled = False
    output_exceeded = False
    exit_code: int | None = None
    spawn_error = ""
    raw_output = b""
    truncated = False

    exe = cmd[0]
    resolved_cmd = list(cmd)
    node_check = os.name == "nt" and check.get("protected_node") is True
    if node_check:
        resolved_cmd[0] = "node" if windows_runner is not None else str(trusted_node_executable())
    elif "/" not in exe and "\\" not in exe and ":" not in exe:
        if windows_runner is not None and exe.casefold() in {"python", "python.exe", "python3", "python3.exe"}:
            import sys
            which = (shutil.which("python3") or shutil.which("python")) if getattr(sys, "frozen", False) else sys.executable
        else:
            which = shutil.which(exe)
        if not which:
            spawn_error = f"FileNotFoundError: executable not found: {exe}"
        else:
            resolved_path = Path(which)
            if worktree_root is not None:
                try:
                    if resolved_path.resolve(strict=False).is_relative_to(worktree_root):
                        spawn_error = f"PermissionError: in-worktree executable rejected: {exe}"
                except OSError:
                    spawn_error = f"OSError: executable path check failed: {exe}"
            resolved_cmd[0] = which

    check_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    existing_pytest = check_env.get("PYTEST_ADDOPTS", "").strip()
    extra_pytest = []
    if os.name == "nt" and "no:xonsh" not in existing_pytest:
        extra_pytest.append("-p no:xonsh")
    if "no:cacheprovider" not in existing_pytest and "cache_dir" not in existing_pytest:
        extra_pytest.append("-p no:cacheprovider")
    if extra_pytest:
        check_env["PYTEST_ADDOPTS"] = " ".join([*( [existing_pytest] if existing_pytest else [] ), *extra_pytest])
    python_paths = check.get("python_paths")
    mount_bindings = check.get("python_mount_bindings") or ()
    if python_paths:
        from .verifier_sandbox import isolated_python_argv

        check_env.update(PYTHONPATH=os.pathsep.join(map(str, python_paths)), PYTHONNOUSERSITE="1")
        if windows_runner is None:
            resolved_cmd = isolated_python_argv(
                Path(resolved_cmd[0]), cmd[1:], python_paths, root=worktree_root, cwd=Path(cwd),
                mount_bindings=mount_bindings,
            )
    if not spawn_error and os.name == "nt":
        from .headless_job import JobDrainUnverified, run_headless_process

        exe_path = Path(resolved_cmd[0])
        if not exe_path.is_absolute() and not (node_check and windows_runner is not None):
            spawn_error = f"FileNotFoundError: executable path must be absolute: {exe}"
        else:
            try:
                runner = run_headless_process if windows_runner is None else windows_runner
                run_kwargs = {"timeout": eff_timeout, "output_limit": max(8 * 1024 * 1024, max_output_bytes * 64),
                              "cancelled": cancelled if callable(cancelled) else None}
                if python_paths and windows_runner is not None:
                    run_kwargs["python_paths"] = python_paths
                    if mount_bindings:
                        run_kwargs["mount_bindings"] = mount_bindings
                if windows_runner is None and node_check:
                    with tempfile.TemporaryDirectory(prefix="teamup-node-check-") as temp:
                        node_env = {key: value for key, value in check_env.items()
                                    if key.upper() not in ("NODE_OPTIONS", "NODE_PATH")}
                        node_env.update(TEMP=temp, TMP=temp, NPM_CONFIG_CACHE=str(Path(temp) / "npm-cache"),
                                        NODE_DISABLE_COMPILE_CACHE="1")
                        node_args = vite_verification_argv(
                            exe_path, resolved_cmd[1:], root=worktree_root, cwd=Path(cwd), temp=Path(temp),
                            bridge=Path(__file__).resolve().with_name("verifier_vite_bridge.cjs"), isolated=False,
                        )
                        if node_args is None:
                            node_args = [resolved_cmd[0], "--preserve-symlinks", "--preserve-symlinks-main",
                                         *(temp if arg == "<temp>" else arg for arg in resolved_cmd[1:])]
                        job_res = runner(node_args, cwd, env=node_env, **run_kwargs)
                else:
                    if windows_runner is None:
                        run_kwargs["env"] = check_env
                    job_res = runner(resolved_cmd, cwd, **run_kwargs)
                raw_output = (job_res.stdout or b"") + (job_res.stderr or b"")
                truncated = len(raw_output) > max_output_bytes or job_res.status == "output_limit"
                if job_res.status == "timeout":
                    timed_out = True
                elif job_res.status == "cancelled":
                    was_cancelled = True
                elif job_res.status == "output_limit":
                    output_exceeded = True
                    exit_code = int(job_res.exit_code)
                elif job_res.status == "exited":
                    exit_code = int(job_res.exit_code)
            except JobDrainUnverified:
                raise
            except (OSError, ValueError) as exc:
                spawn_error = f"{type(exc).__name__}: {exc}"
    elif not spawn_error:
        buf = bytearray()
        tail = bytearray()

        def _drain(pipe: Any) -> None:
            nonlocal truncated
            try:
                while True:
                    chunk = pipe.read(4096)
                    if not chunk:
                        break
                    tail.extend(chunk)
                    del tail[:-max_output_bytes]
                    remaining = max_output_bytes - len(buf)
                    if remaining > 0:
                        buf.extend(chunk[:remaining])
                        if len(chunk) > remaining:
                            truncated = True
                    else:
                        truncated = True
            except OSError:
                pass
            finally:
                try:
                    pipe.close()
                except OSError:
                    pass

        try:
            proc = subprocess.Popen(
                resolved_cmd,
                cwd=str(cwd),
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=check_env,
                **windows_no_window_kwargs(),
            )
        except OSError as exc:
            spawn_error = f"{type(exc).__name__}: {exc}"
            proc = None

        if proc is not None:
            reader = Thread(target=_drain, args=(proc.stdout,), daemon=True)
            reader.start()
            wait_deadline = monotonic() + eff_timeout
            while True:
                polled = proc.poll()
                if polled is not None:
                    exit_code = polled
                    break
                if callable(cancelled) and cancelled():
                    was_cancelled = True
                    _terminate_process_tree(proc)
                    break
                rem_wait = wait_deadline - monotonic()
                if rem_wait <= 0.0:
                    timed_out = True
                    _terminate_process_tree(proc)
                    break
                try:
                    exit_code = proc.wait(timeout=min(0.05, rem_wait))
                    break
                except subprocess.TimeoutExpired:
                    continue
            reader.join(timeout=2)
            raw_output = bytes(tail if truncated and (exit_code != 0 or timed_out) else buf)

    check_ok = (not spawn_error) and (not timed_out) and (not was_cancelled) and (not output_exceeded) and (exit_code == 0)
    if spawn_error:
        err_bytes = spawn_error.encode("utf-8", errors="replace")
        preview = _truncate_utf8_preview(
            err_bytes,
            max_output_bytes,
            truncated=len(err_bytes) > max_output_bytes,
        )
    elif check_ok:
        preview = _truncate_utf8_preview(raw_output, max_output_bytes, truncated=truncated)
    else:
        captured = raw_output[-max(max_output_bytes, 6000):].decode("utf-8", errors="replace")
        preview = _failure_excerpt(_safe_failure_text(captured, worktree_root=worktree_root))
        preview = preview.encode("utf-8")[-max_output_bytes:].decode("utf-8", errors="ignore")
        if output_exceeded and not preview:
            preview = "output_limit_exceeded"

    return {
        "name": name,
        "ok": check_ok,
        "required": required,
        "exitCode": exit_code,
        "timedOut": timed_out,
        "cancelled": was_cancelled,
        "outputLimitExceeded": output_exceeded,
        "outputPreview": preview,
    }


def run_verify_hooks(
    worktree_root: str | Path,
    *,
    config_path: str | Path | None = None,
    checks: Sequence[Mapping[str, Any]] | None = None,
    allowed_executables: Iterable[str] | None = None,
    default_timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
) -> dict[str, Any]:
    """Run declarative verification hooks in worktree_root with strict security guardrails."""
    if (
        isinstance(default_timeout_sec, bool)
        or not isinstance(default_timeout_sec, (int, float))
        or not math.isfinite(default_timeout_sec)
        or not 0 < float(default_timeout_sec) <= MAX_TIMEOUT_SEC
    ):
        raise VerifyHookError("verify_hook_config_invalid")
    if isinstance(max_output_bytes, bool) or not isinstance(max_output_bytes, int) or max_output_bytes <= 0:
        raise VerifyHookError("verify_hook_config_invalid")

    root = _validate_worktree_root(worktree_root)
    if checks is not None:
        if isinstance(checks, (str, bytes)) or not isinstance(checks, Sequence) or len(checks) > _MAX_DECL_CHECKS:
            raise VerifyHookError("verify_hook_config_invalid")
        seen: set[str] = set()
        resolved_checks: list[dict[str, Any]] = []
        for entry in checks:
            item = _validate_check_entry(
                entry,
                root,
                allowed_executables=allowed_executables,
                default_timeout_sec=default_timeout_sec,
            )
            if item["name"] in seen:
                raise VerifyHookError("verify_hook_config_invalid")
            seen.add(item["name"])
            resolved_checks.append(item)
    else:
        resolved_checks = load_verify_hooks(
            root,
            config_path=config_path,
            allowed_executables=allowed_executables,
            default_timeout_sec=default_timeout_sec,
        )

    results = [_run_bounded_check(check, max_output_bytes=max_output_bytes) for check in resolved_checks]
    blocked_handback = any((not item["ok"]) and item["required"] for item in results)
    overall_ok = not blocked_handback
    return {
        "ok": overall_ok,
        "passed": overall_ok,
        "blockedHandback": blocked_handback,
        "checks": results,
    }


def _read_frozen_declarative_blobs(repo: Path, base: str, deadline: float) -> list[tuple[str, bytes]]:
    if not _OID.fullmatch(base):
        raise VerifyHookError("verify_hook_config_invalid")
    code = "verify_hook_config_invalid"
    declarations = _tree_files(repo, base, list(_DECLARATIVE_CONFIGS), deadline, code)
    if not declarations:
        return []
    blobs: list[tuple[str, bytes]] = []
    for name in _DECLARATIVE_CONFIGS:
        item = declarations.get(name)
        if not item:
            continue
        oid, size = item
        if not 1 <= size <= _MAX_DECL_CONFIG_BYTES:
            raise VerifyHookError(code)
        raw = _read_git(repo, deadline, code, "cat-file", "blob", oid.decode("ascii"), limit=size)
        if len(raw) != size:
            raise VerifyHookError(code)
        blobs.append((name, raw))
    return blobs


def declarative_config_info(
    repo: Path,
    base: str,
    *,
    deadline_mono: float | None = None,
) -> tuple[str, int] | None:
    """Pure git-tree check safe for SYSTEM coordinator: returns (SHA-256, min_required_checks) or None."""
    if deadline_mono is not None:
        if monotonic() >= float(deadline_mono):
            raise VerifyHookError("verify_hook_timeout")
        deadline = min(monotonic() + _BUDGET_SECONDS, float(deadline_mono))
    else:
        deadline = monotonic() + _BUDGET_SECONDS
    blobs = _read_frozen_declarative_blobs(repo, base, deadline)
    if not blobs:
        return None
    matched: list[tuple[str, int]] = []
    for name, raw in blobs:
        checks, has_checks = _parse_declarative_payload(raw, name, None)
        if has_checks:
            req_count = sum(1 for item in checks if item.get("required", True))
            matched.append((hashlib.sha256(raw).hexdigest(), req_count))
    if len(matched) > 1:
        raise VerifyHookError("verify_hook_config_invalid")
    return matched[0] if matched else None


def declarative_config_sha256(repo: Path, base: str) -> str | None:
    """Pure git-tree check safe for SYSTEM coordinator: returns SHA-256 of frozen base checks or None."""
    info = declarative_config_info(repo, base)
    return info[0] if info is not None else None


def _resolve_frozen_repo(root: Path, repo: Path | None) -> Path:
    """Resolve the backing Git directory when executing from a linked Git worktree."""
    if repo is not None:
        return repo
    pointer = root / ".git"
    if _is_reparse_or_symlink(pointer):
        raise VerifyHookError("verify_hook_config_invalid")
    if pointer.is_file():
        try:
            raw_line = pointer.read_bytes().decode("utf-8").splitlines()[0]
        except (OSError, UnicodeDecodeError, IndexError) as exc:
            raise VerifyHookError("verify_hook_config_invalid") from exc
        if not raw_line.startswith("gitdir: "):
            raise VerifyHookError("verify_hook_config_invalid")
        meta = Path(raw_line.removeprefix("gitdir: ").strip())
        if not meta.is_absolute() or ".." in meta.parts or _is_reparse_or_symlink(meta):
            raise VerifyHookError("verify_hook_config_invalid")
        commondir = meta / "commondir"
        if not commondir.is_file() or _is_reparse_or_symlink(commondir):
            raise VerifyHookError("verify_hook_config_invalid")
        try:
            rel_common = commondir.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise VerifyHookError("verify_hook_config_invalid") from exc
        if rel_common != "../..":
            raise VerifyHookError("verify_hook_config_invalid")
        backing = meta.parent.parent
        if not backing.is_dir() or _is_reparse_or_symlink(backing):
            raise VerifyHookError("verify_hook_config_invalid")
        return backing
    if pointer.is_dir():
        return pointer
    return root


def load_frozen_declarative_hooks(
    repo: Path,
    base: str,
    worktree_root: str | Path,
    *,
    allowed_executables: Iterable[str] | None = None,
    default_timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[list[dict[str, Any]], str | None]:
    """Load declarative verify checks exclusively from the frozen base Git commit."""
    root = _validate_worktree_root(worktree_root)
    deadline = monotonic() + _BUDGET_SECONDS
    blobs = _read_frozen_declarative_blobs(repo, base, deadline)
    if not blobs:
        return [], None
    parsed_configs: list[tuple[list[dict[str, Any]], str]] = []
    for name, raw in blobs:
        checks, has_checks = _parse_declarative_payload(
            raw,
            name,
            root,
            allowed_executables=allowed_executables,
            default_timeout_sec=default_timeout_sec,
        )
        if has_checks:
            parsed_configs.append((checks, hashlib.sha256(raw).hexdigest()))
    if len(parsed_configs) > 1:
        raise VerifyHookError("verify_hook_config_invalid")
    return parsed_configs[0] if parsed_configs else ([], None)


def export_frozen_declarative_material(repo: Path, base: str) -> dict[str, Any] | None:
    """Coordinator-safe export: read declarative verify material exclusively from frozen base commit."""
    deadline = monotonic() + _BUDGET_SECONDS
    blobs = _read_frozen_declarative_blobs(repo, base, deadline)
    if not blobs:
        return None
    matched: list[dict[str, Any]] = []
    for name, raw in blobs:
        checks, has_checks = _parse_declarative_payload(raw, name, None)
        if not has_checks:
            continue
        req_count = sum(1 for item in checks if item.get("required", True))
        matched.append({
            "configSha256": hashlib.sha256(raw).hexdigest(),
            "minRequired": req_count,
            "checks": [
                {
                    "name": item["name"],
                    "command": list(item["command"]),
                    "timeoutSec": float(item["timeout_sec"]),
                    "required": bool(item["required"]),
                    **({"cwdRel": item["cwd_rel"]} if item.get("cwd_rel") is not None else {}),
                }
                for item in checks
            ],
        })
    if len(matched) > 1:
        raise VerifyHookError("verify_hook_config_invalid")
    return matched[0] if matched else None


def compute_worktree_content_sha256(
    worktree_root: str | Path,
    *,
    exclude_rel: set[str] | None = None,
    readonly_mounts: Mapping[str, str] | None = None,
    deadline_mono: float | None = None,
    deadline_epoch: float | None = None,
    cancelled: Any = None,
    max_files: int = 10000,
    max_dirs: int = 4096,
    include_layout: bool = False,
    max_total_bytes: int = 128 * 1024 * 1024,
) -> str:
    """Compute canonical SHA-256 over non-.git regular files in a clean/sealed worktree within bounded limits."""
    def _check_budget() -> None:
        if callable(cancelled) and cancelled():
            raise VerifyHookError("cancelled")
        if deadline_epoch is not None and time.time() >= float(deadline_epoch):
            raise VerifyHookError("verify_hook_timeout")
        if deadline_mono is not None and monotonic() >= float(deadline_mono):
            raise VerifyHookError("verify_hook_timeout")

    _check_budget()
    root = _validate_worktree_root(worktree_root)
    excludes = set(exclude_rel or ())
    mounts = dict(readonly_mounts or {})
    if mounts:
        from .dispatch_spec import normalize_readonly_mounts
        from .readonly_mounts import verify_junction

        try:
            normalize_readonly_mounts([{"target": key, "source": key} for key in mounts])
            for target, mirror in mounts.items():
                verify_junction(root / target, Path(mirror))
        except (OSError, ValueError, TypeError):
            raise VerifyHookError("readonly_mount_tampered") from None
    entries: list[list[str]] = []
    file_count = 0
    dir_count = 0
    total_bytes = 0

    def _walk_err(err: OSError) -> None:
        raise VerifyHookError("verify_hook_config_invalid") from err

    mount_paths = {Path(target) for target in mounts}
    for parent_name, dirs, files in os.walk(root, onerror=_walk_err, followlinks=False):
        _check_budget()
        parent = Path(parent_name)
        dirs[:] = sorted(name for name in dirs if (parent / name).relative_to(root) not in mount_paths)
        files.sort()
        if parent == root and ".git" in dirs:
            if include_layout or _is_reparse_or_symlink(parent / ".git"):
                raise VerifyHookError("verify_hook_config_invalid")
            dirs.remove(".git")
        if parent == root and ".git" in files:
            git_entry = parent / ".git"
            if _is_reparse_or_symlink(git_entry):
                raise VerifyHookError("verify_hook_config_invalid")
            if not include_layout:
                files.remove(".git")
        for d in dirs:
            _check_budget()
            dir_count += 1
            if dir_count > max_dirs:
                raise VerifyHookError("verify_hook_failed")
            dp = parent / d
            if include_layout:
                entries.append([dp.relative_to(root).as_posix() + "/", ""])
            if d.casefold().rstrip(" .") == ".git" or _is_reparse_or_symlink(dp):
                raise VerifyHookError("verify_hook_config_invalid")
        for f in files:
            _check_budget()
            fp = parent / f
            git_pointer = include_layout and parent == root and f == ".git"
            if (not git_pointer and f.casefold().rstrip(" .") == ".git") or _is_reparse_or_symlink(fp):
                raise VerifyHookError("verify_hook_config_invalid")
            try:
                st = fp.lstat()
            except OSError as exc:
                raise VerifyHookError("verify_hook_config_invalid") from exc
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise VerifyHookError("verify_hook_config_invalid")
            rel = fp.relative_to(root).as_posix()
            if rel in excludes:
                continue
            file_count += 1
            if file_count > max_files:
                raise VerifyHookError("verify_hook_failed")
            h = hashlib.sha256()
            try:
                with fp.open("rb") as fh:
                    while chunk := fh.read(1048576):
                        _check_budget()
                        total_bytes += len(chunk)
                        if total_bytes > max_total_bytes:
                            raise VerifyHookError("verify_hook_failed")
                        h.update(chunk)
            except OSError as exc:
                raise VerifyHookError("verify_hook_config_invalid") from exc
            entries.append([rel, h.hexdigest()])
    entries.sort(key=lambda pair: pair[0])
    encoded = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _execute_resolved_checks(
    root: Path,
    resolved_checks: list[dict[str, Any]],
    *,
    config_sha: str,
    max_output_bytes: int,
    deadline_mono: float | None = None,
    cancelled: Any = None,
    windows_runner=None,
    readonly_mounts=None,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    mutated_worktree = False
    hash_error_code = ""
    candidate_sha_before = ""
    try:
        candidate_sha_before = compute_worktree_content_sha256(
            root, deadline_mono=deadline_mono, cancelled=cancelled,
            **({"readonly_mounts": readonly_mounts} if readonly_mounts else {}),
        )
    except VerifyHookError as exc:
        hash_error_code = exc.code

    if not hash_error_code:
        for check in resolved_checks:
            res = _run_bounded_check(
                check,
                max_output_bytes=max_output_bytes,
                worktree_root=root,
                deadline_mono=deadline_mono,
                cancelled=cancelled,
                **({"windows_runner": windows_runner} if windows_runner is not None else {}),
            )
            results.append(res)
            if res.get("cancelled"):
                break
            # In writable (Medium-IL) runs with multiple checks, verify per check so mutation attribution is exact;
            # in read-only AppContainer (`windows_runner is not None`), verify once after all checks.
            if windows_runner is None and len(resolved_checks) > 1:
                try:
                    mid_sha = compute_worktree_content_sha256(
                        root, deadline_mono=deadline_mono, cancelled=cancelled,
                        **({"readonly_mounts": readonly_mounts} if readonly_mounts else {}),
                    )
                except VerifyHookError as exc:
                    hash_error_code = exc.code
                    break
                if mid_sha != candidate_sha_before:
                    res["ok"] = False
                    res["mutatedWorktree"] = True
                    mutated_worktree = True
                    break
            # Fail-fast short-circuit: stop running heavy downstream checks (e.g. vite build)
            # immediately after any required check fails.
            if (not res["ok"]) and check["required"]:
                break
        if results and not mutated_worktree and not hash_error_code and not any(item.get("cancelled") for item in results):
            if windows_runner is not None or len(resolved_checks) == 1:
                try:
                    cur_sha = compute_worktree_content_sha256(
                        root, deadline_mono=deadline_mono, cancelled=cancelled,
                        **({"readonly_mounts": readonly_mounts} if readonly_mounts else {}),
                    )
                except VerifyHookError as exc:
                    hash_error_code = exc.code
                else:
                    if cur_sha != candidate_sha_before:
                        results[-1]["ok"] = False
                        results[-1]["mutatedWorktree"] = True
                        mutated_worktree = True

    failed_required = [item for item in results if (not item["ok"]) and item["required"]]
    any_cancelled = (hash_error_code == "cancelled") or any(item.get("cancelled") for item in results)
    blocked_handback = any_cancelled or bool(hash_error_code) or mutated_worktree or bool(failed_required)
    reason_code = ""
    if any_cancelled:
        reason_code = "cancelled"
    elif hash_error_code:
        reason_code = hash_error_code
    elif mutated_worktree:
        reason_code = "verify_hook_failed"
    elif blocked_handback:
        reason_code = "verify_hook_timeout" if any(item["timedOut"] for item in failed_required) else "verify_hook_failed"
    passed_count = sum(1 for item in results if item["ok"])
    required_passed = sum(1 for item in results if item["ok"] and item["required"])
    overall_ok = not blocked_handback
    failed_summary = ""
    if mutated_worktree:
        mut_names = [item["name"] for item in results if item.get("mutatedWorktree")]
        failed_summary = f"{mut_names[0] if mut_names else 'verify'}: check mutated candidate worktree bytes"
    elif hash_error_code:
        failed_summary = hash_error_code
    elif failed_required:
        snippets = [
            f"{item['name']}(exit={item['exitCode']}): {(item.get('outputPreview') or '').strip()[:120]}"
            for item in failed_required[:3]
        ]
        failed_summary = "; ".join(snippets)[:400]
    return {
        "configured": True,
        "ok": overall_ok,
        "passed": overall_ok,
        "blockedHandback": blocked_handback,
        "reasonCode": reason_code,
        "configSha256": config_sha,
        **({"worktreeSha256": candidate_sha_before} if overall_ok and candidate_sha_before else {}),
        "passedCount": passed_count,
        "requiredPassedCount": required_passed,
        "failedSummary": failed_summary,
        "checks": results,
    }


_FAILURE_KEYS = {"checkName", "exitCode", "mutatedWorktree", "timedOut", "outputPreview"}
_FAILURE_PATH = re.compile(r"(?i)(?<![a-z0-9])(?:[a-z]:[\\/]|[\\/]{2})[^\s\"'<>|;:,)]+")
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_FAILURE_ANCHORS = (
    re.compile(r"(?m)^.*short test summary info.*$"),
    re.compile(r"(?m)^Traceback \(most recent call last\):"),
    re.compile(r"(?m)^(?:FAILED|ERROR)[ 	]+"),
)
FAILURE_PREVIEW_CHARS = 1500
FAILURE_JSON_BYTES = 2800


def _safe_failure_text(value: str, *, worktree_root=None, python_roots=None, home_root=None) -> str:
    from .readable_diff import redact_secrets_only

    text = _ANSI_ESCAPE.sub("", value.replace("\r\n", "\n"))
    text = "".join(c for c in text if c in "\n\t" or not unicodedata.category(c).startswith("C"))
    text = redact_secrets_only(text)
    roots = [(worktree_root, "<repo>")]
    roots.extend((path, "<python>") for path in (python_roots or (sys.prefix, sys.base_prefix)))
    roots.extend((path, "<home>") for path in (home_root or Path.home(), os.environ.get("USERPROFILE")))
    for root, replacement in sorted(roots, key=lambda item: -len(str(item[0] or ""))):
        if not root:
            continue
        parts = re.split(r"[\\/]", str(root).rstrip("\\/"))
        pattern = r"(?<![a-z0-9_])" + r"[\\/]".join(map(re.escape, parts))
        pattern += r"(?:[\\/]|(?=$|[\s\"'<>|;:,)]))"
        text = re.sub(pattern, replacement + "/", text, flags=re.I)
    return _FAILURE_PATH.sub("[local path]", text).strip()


def _failure_excerpt(text: str) -> str:
    if len(text) <= FAILURE_PREVIEW_CHARS:
        return text
    for pattern in _FAILURE_ANCHORS:
        for anchor in pattern.finditer(text, len(text) - FAILURE_PREVIEW_CHARS):
            return text[anchor.start():].strip()
    return text[-FAILURE_PREVIEW_CHARS:].strip()


def valid_verify_failure(value: Any) -> bool:
    if not isinstance(value, dict) or value.keys() != _FAILURE_KEYS:
        return False
    name, preview, code = value["checkName"], value["outputPreview"], value["exitCode"]
    return (
        isinstance(name, str) and 0 < len(name) <= 64 and "\n" not in name and "\t" not in name
        and isinstance(preview, str) and len(preview) <= FAILURE_PREVIEW_CHARS
        and _safe_failure_text(name) == name and _safe_failure_text(preview) == preview
        and (code is None or type(code) is int and -(2**31) <= code < 2**32)
        and type(value["mutatedWorktree"]) is bool and type(value["timedOut"]) is bool
        and len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= FAILURE_JSON_BYTES
    )


def verify_failure_from_checks(result: dict, *, require_all=False, worktree_root=None) -> dict | None:
    checks = result.get("checks", [])
    failure = next((check for check in checks if check.get("mutatedWorktree")), None)
    if failure is None:
        failure = next((check for check in checks if (require_all or check.get("required")) and not check.get("ok")), None)
    if failure is None:
        return None
    name = _safe_failure_text(str(failure.get("name") or "verify")).replace("\n", " ").replace("\t", " ")
    preview = _failure_excerpt(_safe_failure_text(
        str(failure.get("outputPreview") or ""), worktree_root=worktree_root,
    ))
    value = {
        "checkName": name[:64].strip() or "verify",
        "exitCode": failure.get("exitCode"),
        "mutatedWorktree": bool(failure.get("mutatedWorktree")),
        "timedOut": bool(failure.get("timedOut")),
        "outputPreview": "",
    }
    # Truncation must respect the serialized byte budget and preserve redaction.
    preview = preview.strip()
    while preview:
        value["outputPreview"] = preview
        if valid_verify_failure(value):
            return value
        preview = preview[1:].lstrip()
    value["outputPreview"] = ""
    return value if valid_verify_failure(value) else None


def stored_verify_failure(lease: dict, reason: str) -> dict | None:
    if reason not in ("verify_hook_failed", "verify_hook_timeout", "headless_timed_out"):
        return None
    diagnostic = lease.get("diagnostic")
    failure = diagnostic.get("verifyFailure") if isinstance(diagnostic, dict) else None
    return failure if valid_verify_failure(failure) else None


def run_lease_verify_hooks(
    worktree_root: str | Path,
    verify_material: Mapping[str, Any] | None,
    *,
    allowed_executables: Iterable[str] | None = None,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
    deadline_mono: float | None = None,
    cancelled: Any = None,
    windows_runner=None,
    readonly_mounts=None,
) -> dict[str, Any]:
    """Run declarative verify checks purely from coordinator-supplied lease verifyMaterial (zero staging.git ACL)."""
    if isinstance(max_output_bytes, bool) or not isinstance(max_output_bytes, int) or max_output_bytes <= 0:
        raise VerifyHookError("verify_hook_config_invalid")
    root = _validate_worktree_root(worktree_root)
    if verify_material is None:
        return {
            "configured": False,
            "ok": True,
            "passed": True,
            "blockedHandback": False,
            "reasonCode": "",
            "configSha256": "",
            "passedCount": 0,
            "requiredPassedCount": 0,
            "failedSummary": "",
            "checks": [],
        }
    if not isinstance(verify_material, Mapping):
        raise VerifyHookError("verify_hook_config_invalid")
    cfg_sha = verify_material.get("configSha256")
    min_req = verify_material.get("minRequired")
    raw_checks = verify_material.get("checks")
    raw_python_paths = verify_material.get("verifyPythonPath", [])
    from .dispatch_spec import normalize_exclusive_path

    mounts_map = readonly_mounts or {}
    python_mount_bindings: list[tuple[Path, Path]] = []
    try:
        if not isinstance(raw_python_paths, list) or len(raw_python_paths) > 4:
            raise ValueError
        python_paths = []
        for relative in raw_python_paths:
            if normalize_exclusive_path(relative) != relative:
                raise ValueError
            cand = root / relative
            matched_binding = None
            for rel_target, mirror_str in mounts_map.items():
                mount_root = root / rel_target
                if cand == mount_root or cand.is_relative_to(mount_root):
                    from .readonly_mounts import verify_junction

                    mirror = Path(mirror_str)
                    verify_junction(mount_root, mirror)
                    sub = cand.relative_to(mount_root)
                    _validate_contained_path(mirror, mirror / sub if str(sub) != "." else mirror, expect_dir=True)
                    matched_binding = (mount_root, mirror)
                    break
            if matched_binding is not None:
                python_paths.append(cand)
                if matched_binding not in python_mount_bindings:
                    python_mount_bindings.append(matched_binding)
            else:
                python_paths.append(_validate_contained_path(root, relative, expect_dir=True))
        # Auto-wire Coordinator-approved read-only Python site-packages mounts (e.g. .teamup-pydeps
        # or .venv/Lib/site-packages) so python -m pytest works without per-card verifyPythonPath boilerplate.
        for rel_target, mirror_str in mounts_map.items():
            norm_rel = rel_target.replace("\\", "/").strip("/").casefold()
            if norm_rel == ".teamup-pydeps" or norm_rel.endswith("/site-packages") or norm_rel == "site-packages":
                mount_root = root / rel_target
                if mount_root not in python_paths:
                    from .readonly_mounts import verify_junction

                    mirror = Path(mirror_str)
                    verify_junction(mount_root, mirror)
                    _validate_contained_path(mirror, mirror, expect_dir=True)
                    python_paths.append(mount_root)
                    binding = (mount_root, mirror)
                    if binding not in python_mount_bindings:
                        python_mount_bindings.append(binding)
    except (OSError, ValueError, VerifyHookError):
        raise VerifyHookError("verify_hook_config_invalid") from None
    if (not isinstance(cfg_sha, str) or not re.fullmatch(r"[a-f0-9]{64}", cfg_sha)
            or type(min_req) is not int or min_req < 0
            or not isinstance(raw_checks, Sequence) or isinstance(raw_checks, (str, bytes))
            or len(raw_checks) > _MAX_DECL_CHECKS):
        raise VerifyHookError("verify_hook_config_invalid")
    resolved_checks: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for raw_entry in raw_checks:
        if not isinstance(raw_entry, Mapping):
            raise VerifyHookError("verify_hook_config_invalid")
        if not set(raw_entry.keys()) <= {"name", "command", "timeoutSec", "required", "cwdRel"}:
            raise VerifyHookError("verify_hook_config_invalid")
        cwd_rel_val = raw_entry.get("cwdRel")
        if cwd_rel_val is not None:
            if not isinstance(cwd_rel_val, str) or not cwd_rel_val.strip() or "\x00" in cwd_rel_val:
                raise VerifyHookError("verify_hook_config_invalid")
            cand_rel = Path(cwd_rel_val)
            if cand_rel.is_absolute() or cand_rel.drive or cand_rel.root or ".." in cand_rel.parts:
                raise VerifyHookError("verify_hook_config_invalid")
        translated = {
            "name": raw_entry.get("name"),
            "command": raw_entry.get("command"),
            "timeout_sec": raw_entry.get("timeoutSec", DEFAULT_TIMEOUT_SEC),
            "required": raw_entry.get("required", True),
            **({"cwd": cwd_rel_val} if "cwdRel" in raw_entry else {}),
        }
        chk = _validate_check_entry(translated, root, allowed_executables=allowed_executables)
        if chk["name"] in seen_names:
            raise VerifyHookError("verify_hook_config_invalid")
        seen_names.add(chk["name"])
        if python_paths and chk["command"][0].casefold() in {"python", "python.exe", "python3", "python3.exe"}:
            chk["python_paths"] = python_paths
            if python_mount_bindings:
                chk["python_mount_bindings"] = python_mount_bindings
        if chk["command"][0].casefold() in {"node", "node.exe"} and os.name == "nt":
            _validate_node_entry(root, chk, readonly_mounts or {})
            chk["protected_node"] = True
        resolved_checks.append(chk)
    if sum(1 for item in resolved_checks if item["required"]) != min_req:
        raise VerifyHookError("verify_hook_config_invalid")
    return _execute_resolved_checks(
        root,
        resolved_checks,
        config_sha=cfg_sha,
        max_output_bytes=max_output_bytes,
        deadline_mono=deadline_mono,
        cancelled=cancelled,
        **({"windows_runner": windows_runner} if windows_runner is not None else {}),
        readonly_mounts=readonly_mounts,
    )


_CARD_VERIFY_MAX_COMMANDS = 4
_CARD_VERIFY_MAX_ARGS = 24
_CARD_VERIFY_MAX_ARG_LEN = 240
_CARD_VERIFY_TIMEOUT_SEC = 180
_SHELL_META_RE = re.compile(r"[;&|`$<>()%^]|\r|\n|\x00")
_PYTHON_FORBIDDEN_FLAGS = frozenset({"-c", "--command"})
_GIT_FORBIDDEN_FLAGS = frozenset({"-c", "--config-env", "--exec-path", "--git-dir", "--work-tree"})


def _has_control_or_bidi(text: str) -> bool:
    import unicodedata

    for ch in text:
        if ord(ch) < 32 or ord(ch) == 127:
            return True
        if unicodedata.category(ch) in ("Cc", "Cf"):
            return True
    return False


def _vite_build_options(args: Sequence[str]) -> dict[str, Any] | None:
    """Translate the supported, read-only subset of the Vite build CLI."""
    if not args or tuple(part.casefold() for part in PurePosixPath(args[0].replace(chr(92), "/")).parts[-4:]) != (
        "node_modules", "vite", "bin", "vite.js",
    ):
        return None
    if len(args) < 4 or args[1] != "build" or len(args) % 2:
        raise ValueError("invalid_cli_card_verify_commands")
    options = dict(zip(args[2::2], args[3::2]))
    if len(options) != (len(args) - 2) // 2 or options.get("--outDir") != "<temp>":
        raise ValueError("invalid_cli_card_verify_commands")
    for flag, value in options.items():
        if flag == "--outDir":
            continue
        if (flag, value) in (("--configLoader", "native"), ("--emptyOutDir", "false")):
            continue
        if flag == "--mode" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
            continue
        if flag == "--base" and (value in (".", "./", "/") or re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+/?", value)):
            continue
        if flag == "--config":
            path = PurePosixPath(value)
            if (not path.is_absolute() and ".." not in path.parts and chr(92) not in value and ":" not in value
                    and path.suffix.casefold() in {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"}):
                continue
        raise ValueError("invalid_cli_card_verify_commands")
    return options


def vite_verification_argv(
    node: Path, args: Sequence[str], *, root: Path, cwd: Path, temp: Path, bridge: Path, isolated: bool,
) -> list[str] | None:
    options = _vite_build_options(args)
    if options is None:
        return None
    config = options.get("--config")
    if config is not None:
        config = str(_validate_contained_path(root, cwd / config, expect_dir=False))
    entry = cwd / args[0]
    project = _validate_contained_path(root, entry.parents[3], expect_dir=True)
    plan = {
        "entry": str(entry),
        "project": str(project),
        "outDir": str(temp),
        "configFile": config,
        "mode": options.get("--mode"),
        "base": options.get("--base"),
        "isolated": isolated,
    }
    return [str(node), "--preserve-symlinks", "--preserve-symlinks-main",
            str(bridge), json.dumps(plan, ensure_ascii=True, separators=(",", ":"))]


def _validate_card_argv_safety(argv: list[str]) -> None:
    exe = argv[0].casefold()
    args = argv[1:]
    if exe in ("python", "python.exe", "python3", "python3.exe"):
        for arg in args:
            low = arg.casefold()
            if (low in _PYTHON_FORBIDDEN_FLAGS
                    or (low.startswith("-") and not low.startswith("--") and "c" in low[1:])
                    or low.startswith("--command=")):
                raise ValueError("invalid_cli_card_verify_commands")
    elif exe in ("node", "node.exe"):
        # Allow either `node --check <file>` (syntax check only) or `node <script> [args...]`.
        if not args:
            raise ValueError("invalid_cli_card_verify_commands")
        if args[0] == "--check":
            if len(args) != 2 or not args[1] or args[1].startswith("-"):
                raise ValueError("invalid_cli_card_verify_commands")
        elif args[0].startswith("-"):
            raise ValueError("invalid_cli_card_verify_commands")
        else:
            _vite_build_options(args)
    elif exe in ("git", "git.exe"):
        for arg in args:
            low = arg.casefold()
            if (low in _GIT_FORBIDDEN_FLAGS
                    or any(low.startswith(flag + "=") for flag in _GIT_FORBIDDEN_FLAGS)):
                raise ValueError("invalid_cli_card_verify_commands")


def _validate_node_entry(root, check, mounts):
    from .readonly_mounts import verify_junction

    command = check["command"]
    try:
        _validate_card_argv_safety(command)
        if len(command) == 3 and command[1] == "--check":
            target_arg = command[2]
        else:
            options = _vite_build_options(command[1:])
            if options and "--config" in options:
                _validate_contained_path(root, Path(check["cwd"]) / options["--config"], expect_dir=False)
            target_arg = command[1]
        relative = Path(target_arg)
        if relative.is_absolute() or relative.drive or relative.root or ".." in relative.parts:
            raise ValueError
        script = Path(check["cwd"]) / relative
        for rel_target, mirror in mounts.items():
            target = root / rel_target
            if script.is_relative_to(target):
                mirror = Path(mirror)
                verify_junction(target, mirror)
                _validate_contained_path(mirror, script.relative_to(target), expect_dir=False)
                break
        else:
            _validate_contained_path(root, script, expect_dir=False)
    except (OSError, ValueError, VerifyHookError):
        raise VerifyHookError("verify_hook_config_invalid") from None


def normalize_card_verify_commands(raw_commands: Any) -> list[list[str]]:
    """Validate and normalize per-card verifyCommands into allowlisted argv lists (no shell interpreters)."""
    import shlex

    if not isinstance(raw_commands, list) or not 1 <= len(raw_commands) <= _CARD_VERIFY_MAX_COMMANDS:
        raise ValueError("invalid_cli_card_verify_commands")
    normalized: list[list[str]] = []
    for entry in raw_commands:
        if isinstance(entry, str):
            text = entry.strip()
            shell_check = re.sub(r'(?<!\S)<temp>(?!\S)', "", text)
            if not text or len(text) > 512 or "\\" in text or _SHELL_META_RE.search(shell_check) or _has_control_or_bidi(text):
                raise ValueError("invalid_cli_card_verify_commands")
            try:
                argv = shlex.split(text, posix=True)
            except ValueError:
                raise ValueError("invalid_cli_card_verify_commands") from None
        elif isinstance(entry, list):
            argv = entry
        else:
            raise ValueError("invalid_cli_card_verify_commands")
        if (not isinstance(argv, list) or not 1 <= len(argv) <= _CARD_VERIFY_MAX_ARGS
                or any(not isinstance(a, str) or not a.strip() or len(a) > _CARD_VERIFY_MAX_ARG_LEN
                       or (_SHELL_META_RE.search(a) and a != "<temp>") or _has_control_or_bidi(a) for a in argv)
                or ("<temp>" in argv[1:] and argv[0].casefold() not in ("node", "node.exe"))
                or "/" in argv[0] or "\\" in argv[0] or ":" in argv[0]):
            raise ValueError("invalid_cli_card_verify_commands")
        try:
            cleaned = _validate_command(argv, None)
        except VerifyHookError:
            raise ValueError("invalid_cli_card_verify_commands") from None
        _validate_card_argv_safety(cleaned)
        normalized.append(cleaned)
    return normalized


def merge_verify_material(
    repo_material: dict[str, Any] | None,
    card_verify_commands: list[list[str]] | None,
    verify_python_path: list[str] | None = None,
) -> dict[str, Any] | None:
    """Merge frozen repo declarative verifyMaterial with High-IL approved per-card verifyCommands."""
    if not card_verify_commands and (not verify_python_path or not repo_material):
        return repo_material
    checks: list[dict[str, Any]] = []
    existing_names: set[str] = set()
    if isinstance(repo_material, dict) and isinstance(repo_material.get("checks"), list):
        for c in repo_material["checks"]:
            if isinstance(c, dict):
                checks.append(dict(c))
                if isinstance(c.get("name"), str):
                    existing_names.add(c["name"])
    seq = 1
    for argv in card_verify_commands or ():
        while f"card-verify-{seq}" in existing_names:
            seq += 1
        name = f"card-verify-{seq}"
        existing_names.add(name)
        seq += 1
        checks.append({
            "name": name,
            "command": list(argv),
            "timeoutSec": _CARD_VERIFY_TIMEOUT_SEC,
            "required": True,
        })
    if len(checks) > _MAX_DECL_CHECKS:
        raise VerifyHookError("verify_hook_config_invalid")
    min_req = sum(1 for item in checks if item.get("required", True))
    canonical_payload = json.dumps(
        {
            "repoConfigSha256": (repo_material or {}).get("configSha256", "") if isinstance(repo_material, dict) else "",
            "cardVerifyCommands": [list(cmd) for cmd in card_verify_commands or ()],
            **({"verifyPythonPath": verify_python_path} if verify_python_path else {}),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    merged_sha = hashlib.sha256(canonical_payload).hexdigest()
    return {
        "configSha256": merged_sha,
        "minRequired": min_req,
        "checks": checks,
        **({"verifyPythonPath": verify_python_path} if verify_python_path else {}),
    }


def merge_verify_material_info(
    repo_decl_info: tuple[str, int] | None,
    card_verify_commands: list[list[str]] | None,
    verify_python_path: list[str] | None = None,
) -> tuple[str, int] | None:
    """Compute the exact (configSha256, minRequired) pair matching merge_verify_material."""
    if not card_verify_commands and (not verify_python_path or repo_decl_info is None):
        return repo_decl_info
    repo_sha = repo_decl_info[0] if repo_decl_info is not None else ""
    repo_req = repo_decl_info[1] if repo_decl_info is not None else 0
    canonical_payload = json.dumps(
        {
            "repoConfigSha256": repo_sha,
            "cardVerifyCommands": [list(cmd) for cmd in card_verify_commands or ()],
            **({"verifyPythonPath": verify_python_path} if verify_python_path else {}),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical_payload).hexdigest(), repo_req + len(card_verify_commands or ())


def run_frozen_verify_hooks(
    worktree_root: str | Path,
    base_commit: str,
    *,
    repo: Path | None = None,
    allowed_executables: Iterable[str] | None = None,
    default_timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
    deadline_mono: float | None = None,
    cancelled: Any = None,
) -> dict[str, Any]:
    """Run declarative verify checks declared on frozen base_commit inside Medium-IL worktree_root."""
    if (
        isinstance(default_timeout_sec, bool)
        or not isinstance(default_timeout_sec, (int, float))
        or not math.isfinite(default_timeout_sec)
        or not 0 < float(default_timeout_sec) <= MAX_TIMEOUT_SEC
    ):
        raise VerifyHookError("verify_hook_config_invalid")
    if isinstance(max_output_bytes, bool) or not isinstance(max_output_bytes, int) or max_output_bytes <= 0:
        raise VerifyHookError("verify_hook_config_invalid")

    root = _validate_worktree_root(worktree_root)
    backing_repo = _resolve_frozen_repo(root, repo)
    resolved_checks, config_sha = load_frozen_declarative_hooks(
        backing_repo,
        base_commit,
        root,
        allowed_executables=allowed_executables,
        default_timeout_sec=default_timeout_sec,
    )
    if config_sha is None:
        return {
            "configured": False,
            "ok": True,
            "passed": True,
            "blockedHandback": False,
            "reasonCode": "",
            "configSha256": "",
            "passedCount": 0,
            "requiredPassedCount": 0,
            "failedSummary": "",
            "checks": [],
        }
    return _execute_resolved_checks(
        root,
        resolved_checks,
        config_sha=config_sha,
        max_output_bytes=max_output_bytes,
        deadline_mono=deadline_mono,
        cancelled=cancelled,
    )
