"""Run bounded, allowlisted checks against a sealed candidate commit.

Declarations are read exclusively from the frozen base. The supported YAML
form is the versioned hook list documented by the equivalent JSON schema.
"""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from time import monotonic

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
    if len(declarations) != 1:
        raise VerifyHookError(code)
    name, (oid, size) = next(iter(declarations.items()))
    if not 1 <= size <= _MAX_CONFIG_BYTES:
        raise VerifyHookError(code)
    raw = _read_git(repo, deadline, code, "cat-file", "blob", oid.decode("ascii"), limit=size)
    if len(raw) != size:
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
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", _SYNTAX_CHECK, command],
            cwd=repo, input=payload, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=remaining, check=False,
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
