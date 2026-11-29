"""Project a sealed Git handback into a bounded, redacted board diff."""
from __future__ import annotations

from difflib import unified_diff
from itertools import islice
import json
from pathlib import Path
import re
from time import monotonic

from .attempt_worktree import GitOutputLimitError, _git
from .core import digest
from .snapshot import _public_ref


ROLES = frozenset({"dsh", "opencode", "kimiwork", "kimicode", "antigravity"})
TASK_REF = re.compile(r"TASK-[A-F0-9]{8}\Z")
MAX_FILES = 16
MAX_DIFF_BYTES = 48 * 1024
_MAX_BLOB_BYTES = 16 * 1024
_MAX_BLOB_LINES = 400
_GIT_SECONDS = 3.5
_RAW_ENTRY = re.compile(
    rb":(000000|100644|100755) (000000|100644|100755) "
    rb"([a-f0-9]{40}|[a-f0-9]{64}) ([a-f0-9]{40}|[a-f0-9]{64}) ([AMD])"
)
_TYPES = frozenset({".css", ".html", ".js", ".md", ".py", ".ts", ".tsx"})
_WORKBENCH_PATHS = frozenset(
    "window/kimi_vendor/" + name for name in
    ("app.js", "index.html", "public-projection.js", "styles.css", "window-status.js", "workbench.js")
)
# Never advertise arbitrary tracked paths or rely on secret-pattern recognition.
_SAFE_LINES = frozenset({"", "{", "}", "};", "});", "else {", "} else {", "return;", "pass"})
_STATUS = {b"A": "added", b"D": "deleted", b"M": "modified"}


def _changes(repo: Path, base: str, commit: str, deadline: float):
    stream = _git(repo, "diff-tree", "--raw", "--no-abbrev", "-r", "-z", "--no-renames",
                  "--no-commit-id", "--no-ext-diff", "--no-textconv",
                  base, commit, "--", output_limit=64 * 1024, deadline=deadline)
    if not stream:
        return
    fields = stream[:-1].split(b"\0")
    if not stream.endswith(b"\0") or len(fields) % 2 != 0:
        raise ValueError("invalid Git tree changes")
    for index in range(0, len(fields), 2):
        match = _RAW_ENTRY.fullmatch(fields[index])
        path = fields[index + 1].decode("utf-8")
        if not match or any(part.casefold() in ("", ".", "..", ".git") for part in path.split("/")):
            raise ValueError("invalid Git tree entry")
        if re.search(r"[:\\\x00-\x1f\x7f]", path):
            raise ValueError("invalid Git path")
        old_mode, new_mode, old_id, new_id, status = match.groups()
        expected = b"A" if old_mode == b"000000" else b"D" if new_mode == b"000000" else b"M"
        if (status != expected or len(old_id) != len(base) or len(new_id) != len(commit)
                or (old_id == b"0" * len(base)) != (old_mode == b"000000")
                or (new_id == b"0" * len(commit)) != (new_mode == b"000000")):
            raise ValueError("invalid Git object pair")
        if re.fullmatch(r"teamup-headless-[a-f0-9]{20}\.json", path):
            continue
        yield path, old_id, new_id, _STATUS[status]


def _batch_blobs(repo: Path, changes, deadline: float) -> dict[bytes, bytes]:
    ids = dict.fromkeys(oid for path, old_oid, new_oid, _ in changes
                       if Path(path).suffix.casefold() in _TYPES
                       for oid in (old_oid, new_oid) if oid.strip(b"0"))
    if not ids:
        return {}
    headers = _git(repo, "cat-file", "--batch-check", data=b"\n".join(ids) + b"\n",
                   output_limit=len(ids) * 128, deadline=deadline).splitlines()
    if len(headers) != len(ids):
        raise ValueError("Git blob headers incomplete")
    candidates = {}
    for oid, header in zip(ids, headers):
        fields = header.split()
        if len(fields) != 3 or fields[:2] != [oid, b"blob"] or not fields[2].isdigit():
            raise ValueError("invalid Git blob header")
        size = int(fields[2])
        if size <= _MAX_BLOB_BYTES:
            candidates[oid] = size
    if not candidates:
        return {}
    data = _git(repo, "cat-file", "--batch", data=b"\n".join(candidates) + b"\n",
                output_limit=sum(candidates.values()) + len(candidates) * 128, deadline=deadline)
    blobs = {}
    start = 0
    for oid, size in candidates.items():
        header = oid + b" blob " + str(size).encode("ascii") + b"\n"
        if not data.startswith(header, start):
            raise ValueError("Git blob changed during read")
        start += len(header)
        end = start + size
        if data[end:end + 1] != b"\n":
            raise ValueError("Git blob data incomplete")
        blobs[oid] = data[start:end]
        start = end + 1
    if start != len(data):
        raise ValueError("unexpected Git blob data")
    return blobs


def _read_lines(blobs: dict[bytes, bytes], oid: bytes) -> list[str]:
    if not oid.strip(b"0"):
        return []
    data = blobs.get(oid)
    if data is None or b"\0" in data or data.count(b"\n") >= _MAX_BLOB_LINES:
        raise GitOutputLimitError("Git blob has no bounded text view")
    text = data.decode("utf-8").split("\n")
    return [line + "\n" for line in text[:-1]] + ([text[-1]] if text[-1] else [])


def _redacted_patch(before: list[str], after: list[str], path: str, status: str) -> str:
    old_path = "/dev/null" if status == "added" else "a/" + path
    new_path = "/dev/null" if status == "deleted" else "b/" + path
    patch = unified_diff(before, after, fromfile=old_path, tofile=new_path, n=0, lineterm="")
    lines = []
    for index, line in enumerate(patch):
        if index >= 2 and line.startswith(("+", "-", " ")):
            body = line[1:].strip(" \t\r\n")
            lines.append(line[0] + (body if body in _SAFE_LINES else "[redacted]"))
            if not line.endswith("\n"):
                lines.append(r"\ No newline at end of file")
            continue
        lines.append(line)
    return "\n".join(lines)


def project_git_diff(repo: Path, base: str, commit: str, *,
                     deadline: float | None = None) -> tuple[list[dict[str, str]], bool]:
    if (len(base) != len(commit)
            or any(not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", oid) for oid in (base, commit))):
        raise ValueError("unverified Git range")
    if deadline is None:
        deadline = monotonic() + _GIT_SECONDS
    parents = _git(repo, "rev-list", "--parents", "--max-count=1", commit, "--",
                   output_limit=256, deadline=deadline)
    if parents.split() != [commit.encode("ascii"), base.encode("ascii")]:
        raise ValueError("handback commit does not descend directly from its frozen base")
    files = []
    total = 0
    try:
        changes = list(islice(_changes(repo, base, commit, deadline), MAX_FILES + 1))
    except GitOutputLimitError:
        return [], True
    truncated = len(changes) > MAX_FILES
    changes = changes[:MAX_FILES]
    blobs = _batch_blobs(repo, changes, deadline)
    for path, old_id, new_id, status in changes:
        if monotonic() >= deadline:
            raise OSError("Git diff deadline expired")
        suffix = Path(path).suffix.casefold()
        public = path if path in _WORKBENCH_PATHS else f"FILE-{len(files) + 1:02d}"
        if path not in _WORKBENCH_PATHS and suffix in _TYPES:
            public += suffix
        diff = ""
        content = "omitted"
        if suffix in _TYPES:
            try:
                before = _read_lines(blobs, old_id)
                after = _read_lines(blobs, new_id)
                diff = _redacted_patch(before, after, public, status)
                content = "redacted"
            except (GitOutputLimitError, UnicodeError):
                truncated = True
        total += len(public) + len(diff)
        if total > MAX_DIFF_BYTES:
            return files, True
        files.append({"path": public, "diff": diff, "status": status, "content": content})
    return files, truncated


def read_sealed_diff(service, conn, task_ref: str, role: str) -> dict:
    deadline = monotonic() + _GIT_SECONDS
    task_ids = [row[0] for row in conn.execute("SELECT task_id FROM tasks WHERE source='real'")
                if _public_ref("TASK", row[0]) == task_ref]
    unavailable = {"ok": False, "code": "board_diff_not_ready"}
    if len(task_ids) != 1:
        return unavailable
    task_id = task_ids[0]
    branch = conn.execute(
        "SELECT current_attempt, handback_state FROM branches WHERE task_id=? AND role=?",
        (task_id, role),
    ).fetchone()
    if not branch or branch["handback_state"] != "final" or int(branch["current_attempt"]) < 1:
        return unavailable
    key = (task_id, role, branch["current_attempt"])
    attempt = conn.execute(
        "SELECT * FROM attempts WHERE task_id=? AND role=? AND attempt_no=? AND state='handed_back'", key,
    ).fetchone()
    receipts = conn.execute(
        "SELECT * FROM receipts WHERE task_id=? AND role=? AND attempt_no=? "
        "AND source='real' AND kind='handback' AND state='accepted' LIMIT 2", key,
    ).fetchall()
    if not attempt or not attempt["worktree_json"] or len(receipts) != 1:
        return unavailable
    attempt, receipt = dict(attempt), dict(receipts[0])
    refs = json.loads(receipt["refs"])
    meta = json.loads(attempt["worktree_json"])
    expected = f"teamup/{task_id}/{role}/a{branch['current_attempt']}"
    if (not isinstance(meta, dict) or not isinstance(refs, dict) or refs.get("worktree") != meta
            or meta.get("branch") != expected or receipt["receipt_id"] != receipt["handback_id"]
            or service._historical_digest_gaps(receipt)
            or receipt["content_sha256"] != digest({"refs": refs,
                                                   "evidence": json.loads(receipt["evidence_json"]),
                                                   "artifacts": json.loads(receipt["artifacts_json"]),
                                                   "assertions": json.loads(receipt["assertions_json"])})):
        return unavailable
    root, acl, frozen = service._manual_worktree_acl(attempt)
    if (root.parent != Path(meta["worktree_parent"])
            or not re.fullmatch(r"[a-f0-9]{32}", root.name)):
        return unavailable
    acl.verify(root, writable=False, expected_root=frozen)
    service._assert_pinned_worktree(attempt, receipt)
    files, truncated = project_git_diff(Path(meta["staging_repo"]), meta["base"], meta["commit"],
                                        deadline=deadline)
    return {"ok": True, "taskRef": task_ref, "role": role, "files": files, "truncated": truncated}
