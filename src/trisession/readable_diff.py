from __future__ import annotations

from difflib import unified_diff
from itertools import islice, zip_longest
import json
from pathlib import Path
import re
from time import monotonic

from .attempt_worktree import GitOutputLimitError, _git

MAX_FILES = 16
MAX_BLOB_BYTES = 16 * 1024
MAX_BLOB_LINES = 400
MAX_DIFF_BYTES = 96 * 1024
MAX_ROWS = 1600
_GIT_SECONDS = 3.5

_RAW_ENTRY = re.compile(
    rb":(000000|100644|100755|120000) (000000|100644|100755|120000) "
    rb"([a-f0-9]{40}|[a-f0-9]{64}) ([a-f0-9]{40}|[a-f0-9]{64}) ([AMD])"
)
_OID_RE = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
_TYPES = frozenset({
    ".c", ".cfg", ".conf", ".cpp", ".css", ".env", ".go", ".h", ".html",
    ".ini", ".java", ".js", ".json", ".jsx", ".md", ".py", ".rs", ".sh",
    ".sql", ".toml", ".ts", ".tsx", ".txt", ".yaml", ".yml",
})
_STATUS = {b"A": "added", b"D": "deleted", b"M": "modified"}
_HUNK_RE = re.compile(r"@@ -([0-9]+)(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@")
_REDACTED = "[SECRET_REDACTED]"

_PEM_BEGIN_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY(?:\s+BLOCK)?-----")
_PEM_END_RE = re.compile(r"-----END\s+[A-Z0-9 ]*PRIVATE KEY(?:\s+BLOCK)?-----")

_MULTILINE_ASSIGN_RE = re.compile(
    r'(\b[A-Za-z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|DSN|API_KEY|APIKEY|ACCESS_TOKEN|CLIENT_SECRET|PRIVATE_KEY)[A-Za-z0-9_]*)'
    r'(\s*(?::?=|:)\s*)("""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\')',
    re.IGNORECASE,
)

_QUOTED_KV_RE = re.compile(
    r'(["\'])([A-Za-z0-9_.-]*(?:password|passwd|secret|token|dsn|api_key|apikey|access_token|client_secret|private_key|authorization)[A-Za-z0-9_.-]*)\1'
    r'(\s*:\s*)("(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'|[^\s,}\]]+)',
    re.IGNORECASE,
)
_ASSIGN_KV_RE = re.compile(
    r'(\b[A-Za-z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|DSN|API_KEY|APIKEY|ACCESS_TOKEN|CLIENT_SECRET|PRIVATE_KEY)[A-Za-z0-9_]*)'
    r'(\s*(?::?=|:)\s*)("(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'|[^\s,;#"\\\']+)',
    re.IGNORECASE,
)
_URL_USERINFO_RE = re.compile(
    r'([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s:/@"\'<>]+):([^\s/@"\'<>]+)@'
)
_AUTH_SCHEME_RE = re.compile(
    r'(\b(?:Bearer|Basic)\s+)([A-Za-z0-9._~+/=-]{6,})',
    re.IGNORECASE,
)
_TOKEN_PATTERNS = (
    re.compile(r'\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{12,}\b'),
    re.compile(r'\bgh[pousr]_[A-Za-z0-9_]{12,}\b'),
    re.compile(r'\bgithub_pat_[A-Za-z0-9_]{16,}\b'),
    re.compile(r'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{20,}\b'),
    re.compile(r'\bxox[baprs]-[0-9A-Za-z-]{10,}\b'),
    re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b'),
)
_PEM_BASE64_LINE_RE = re.compile(
    r'(?<![A-Za-z0-9_+/=-])(?=[A-Za-z0-9+/]*[0-9+/])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9_+/=-])'
)


def safe_path(path: str) -> str:
    if not isinstance(path, str) or not path:
        raise ValueError("invalid Git path")
    if re.search(r"[:\\\x00-\x1f\x7f]", path):
        raise ValueError("invalid Git path")
    parts = path.split("/")
    if any(part.casefold() in ("", ".", "..", ".git") for part in parts):
        raise ValueError("invalid Git path")
    return path


def redact(text: str) -> str:
    if not text:
        return text
    out = _PEM_BEGIN_RE.sub(_REDACTED, text)
    out = _PEM_END_RE.sub(_REDACTED, out)
    out = _URL_USERINFO_RE.sub(rf"\1{_REDACTED}@", out)
    out = _QUOTED_KV_RE.sub(rf'\1\2\1\3"{_REDACTED}"', out)
    out = _ASSIGN_KV_RE.sub(rf"\1\2{_REDACTED}", out)
    out = _AUTH_SCHEME_RE.sub(rf"\1{_REDACTED}", out)
    for pat in _TOKEN_PATTERNS:
        out = pat.sub(_REDACTED, out)
    out = _PEM_BASE64_LINE_RE.sub(_REDACTED, out)
    return out


def redact_document(text: str) -> str:
    if not text:
        return text

    def _replace_multiline(match: re.Match[str]) -> str:
        key, sep, literal = match.groups()
        extra_lines = literal.count("\n")
        return f"{key}{sep}{_REDACTED}" + (f"\n{_REDACTED}" * extra_lines)

    masked = _MULTILINE_ASSIGN_RE.sub(_replace_multiline, text)
    lines = masked.split("\n")
    out_lines: list[str] = []
    in_pem = False
    for line in lines:
        if _PEM_BEGIN_RE.search(line):
            out_lines.append(_REDACTED)
            in_pem = not bool(_PEM_END_RE.search(line))
            continue
        if in_pem:
            out_lines.append(_REDACTED)
            if _PEM_END_RE.search(line):
                in_pem = False
            continue
        out_lines.append(redact(line))
    return "\n".join(out_lines)


def _git_dir(repo: Path) -> Path:
    dot_git = repo / ".git"
    return dot_git if dot_git.is_dir() else repo


def _changes(git_repo: Path, base: str, commit: str, deadline: float):
    stream = _git(
        git_repo,
        "diff-tree",
        "--raw",
        "--no-abbrev",
        "-r",
        "-z",
        "--no-renames",
        "--no-commit-id",
        "--no-ext-diff",
        "--no-textconv",
        base,
        commit,
        "--",
        output_limit=64 * 1024,
        deadline=deadline,
    )
    if not stream:
        return
    if not stream.endswith(b"\0"):
        raise ValueError("invalid Git tree changes")
    fields = stream[:-1].split(b"\0")
    if len(fields) % 2 != 0:
        raise ValueError("invalid Git tree changes")
    for idx in range(0, len(fields), 2):
        match = _RAW_ENTRY.fullmatch(fields[idx])
        path = fields[idx + 1].decode("utf-8")
        if not match:
            raise ValueError("invalid Git tree entry")
        safe_path(path)
        old_mode, new_mode, old_id, new_id, status = match.groups()
        expected = b"A" if old_mode == b"000000" else b"D" if new_mode == b"000000" else b"M"
        if (
            status != expected
            or len(old_id) != len(base)
            or len(new_id) != len(commit)
            or (old_id == b"0" * len(base)) != (old_mode == b"000000")
            or (new_id == b"0" * len(commit)) != (new_mode == b"000000")
        ):
            raise ValueError("invalid Git object pair")
        is_symlink = old_mode == b"120000" or new_mode == b"120000"
        yield path, old_id, new_id, _STATUS[status], is_symlink


def _batch_blobs(git_repo: Path, changes, deadline: float) -> dict[bytes, bytes]:
    ids: dict[bytes, int] = {}
    for path, old_oid, new_oid, _, is_symlink in changes:
        if is_symlink or Path(path).suffix.casefold() not in _TYPES:
            continue
        for oid in (old_oid, new_oid):
            if oid.strip(b"0"):
                ids[oid] = MAX_BLOB_BYTES
    if not ids:
        return {}
    headers = _git(
        git_repo,
        "cat-file",
        "--batch-check",
        data=b"\n".join(ids) + b"\n",
        output_limit=len(ids) * 128,
        deadline=deadline,
    ).splitlines()
    if len(headers) != len(ids):
        raise ValueError("Git blob headers incomplete")
    candidates: dict[bytes, int] = {}
    for oid, header in zip(ids, headers):
        fields = header.split()
        if len(fields) != 3 or fields[:2] != [oid, b"blob"] or not fields[2].isdigit():
            raise ValueError("invalid Git blob header")
        size = int(fields[2])
        if size <= MAX_BLOB_BYTES:
            candidates[oid] = size
    if not candidates:
        return {}
    data = _git(
        git_repo,
        "cat-file",
        "--batch",
        data=b"\n".join(candidates) + b"\n",
        output_limit=sum(candidates.values()) + len(candidates) * 128,
        deadline=deadline,
    )
    blobs: dict[bytes, bytes] = {}
    start = 0
    for oid, size in candidates.items():
        header = oid + b" blob " + str(size).encode("ascii") + b"\n"
        if not data.startswith(header, start):
            raise ValueError("Git blob changed during read")
        start += len(header)
        end = start + size
        if data[end : end + 1] != b"\n":
            raise ValueError("Git blob data incomplete")
        blobs[oid] = data[start:end]
        start = end + 1
    if start != len(data):
        raise ValueError("unexpected Git blob data")
    return blobs


def _read_redacted_lines(blobs: dict[bytes, bytes], oid: bytes) -> list[str]:
    if not oid.strip(b"0"):
        return []
    data = blobs.get(oid)
    if data is None or len(data) > MAX_BLOB_BYTES or b"\0" in data or data.count(b"\n") >= MAX_BLOB_LINES:
        raise GitOutputLimitError("Git blob exceeds bounded readable diff limit")
    text = redact_document(data.decode("utf-8"))
    split = text.split("\n")
    return [line + "\n" for line in split[:-1]] + ([split[-1]] if split[-1] else [])


def _build_unified_and_rows(
    before: list[str],
    after: list[str],
    display_path: str,
    status: str,
) -> tuple[str, list[dict]]:
    old_path = "/dev/null" if status == "added" else "a/" + display_path
    new_path = "/dev/null" if status == "deleted" else "b/" + display_path
    patch_lines = [
        line.rstrip("\r\n")
        for line in unified_diff(before, after, fromfile=old_path, tofile=new_path, n=3, lineterm="")
    ]
    if not patch_lines:
        return "", []

    rows: list[dict] = []
    deleted: list[tuple[int, str]] = []
    added: list[tuple[int, str]] = []
    old_no = 0
    new_no = 0

    def flush() -> None:
        for old_item, new_item in zip_longest(deleted, added, fillvalue=(None, None)):
            rows.append(
                {
                    "oldNumber": old_item[0],
                    "oldText": old_item[1],
                    "newNumber": new_item[0],
                    "newText": new_item[1],
                }
            )
        deleted.clear()
        added.clear()

    # Skip the two file header lines so body lines starting with '-- ' or '++ ' cannot drift line numbers.
    for line in patch_lines[2:]:
        hunk = _HUNK_RE.match(line)
        if hunk:
            flush()
            old_no = int(hunk.group(1))
            new_no = int(hunk.group(3))
        elif line.startswith("-"):
            deleted.append((old_no, line[1:]))
            old_no += 1
        elif line.startswith("+"):
            added.append((new_no, line[1:]))
            new_no += 1
        elif line.startswith(" "):
            flush()
            rows.append(
                {
                    "oldNumber": old_no,
                    "oldText": line[1:],
                    "newNumber": new_no,
                    "newText": line[1:],
                }
            )
            old_no += 1
            new_no += 1
    flush()
    return "\n".join(patch_lines), rows


def _payload_bytes(files: list[dict], truncated: bool) -> int:
    return len(
        json.dumps(
            {"files": files, "truncated": truncated},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def project_readable_diff(
    repo: Path,
    base: str,
    commit: str,
    *,
    deadline: float | None = None,
) -> tuple[list[dict], bool]:
    if len(base) != len(commit) or not _OID_RE.fullmatch(base) or not _OID_RE.fullmatch(commit):
        raise ValueError("unverified Git range")
    if deadline is None:
        deadline = monotonic() + _GIT_SECONDS
    git_repo = _git_dir(repo)
    parents = _git(
        git_repo,
        "rev-list",
        "--parents",
        "--max-count=1",
        commit,
        "--",
        output_limit=256,
        deadline=deadline,
    )
    if parents.split() != [commit.encode("ascii"), base.encode("ascii")]:
        raise ValueError("handback commit does not descend directly from its frozen base")

    try:
        changes = list(islice(_changes(git_repo, base, commit, deadline), MAX_FILES + 1))
    except GitOutputLimitError:
        return [], True

    truncated = len(changes) > MAX_FILES
    changes = changes[:MAX_FILES]
    blobs = _batch_blobs(git_repo, changes, deadline)

    files: list[dict] = []
    total_rows = 0

    for path, old_id, new_id, status, is_symlink in changes:
        if monotonic() >= deadline:
            raise OSError("Git diff deadline expired")
        display_path = redact(path)
        item_truncated = False

        if is_symlink or Path(path).suffix.casefold() not in _TYPES:
            unified_text, rows, item_truncated = "", [], True
        else:
            try:
                before = _read_redacted_lines(blobs, old_id)
                after = _read_redacted_lines(blobs, new_id)
            except (GitOutputLimitError, UnicodeError):
                unified_text, rows, item_truncated = "", [], True
            else:
                unified_text, rows = _build_unified_and_rows(before, after, display_path, status)

        remaining_rows = max(0, MAX_ROWS - total_rows)
        if len(rows) > remaining_rows:
            rows = rows[:remaining_rows]
            item_truncated = True

        candidate = {
            "path": display_path,
            "status": status,
            "unified": unified_text,
            "rows": rows,
            "truncated": item_truncated,
        }
        if item_truncated:
            truncated = True

        if _payload_bytes([*files, candidate], True) <= MAX_DIFF_BYTES:
            files.append(candidate)
            total_rows += len(rows)
            continue

        meta_only = {
            "path": display_path,
            "status": status,
            "unified": "",
            "rows": [],
            "truncated": True,
        }
        truncated = True
        if _payload_bytes([*files, meta_only], True) <= MAX_DIFF_BYTES:
            files.append(meta_only)
        else:
            break

    return files, truncated
