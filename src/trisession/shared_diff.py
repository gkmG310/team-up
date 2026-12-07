"""Project a sealed Git handback into a bounded, redacted board diff."""
from __future__ import annotations

from difflib import unified_diff
from itertools import islice, zip_longest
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
_DIFF_ENVELOPE_BYTES = 256
_MAX_BLOB_BYTES = 16 * 1024
_MAX_BLOB_LINES = 400
_WORKBENCH_BLOB_BYTES = 96 * 1024
_WORKBENCH_BLOB_LINES = 1600
_MAX_BATCH_BYTES = 1024 * 1024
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
_PUBLIC_LINE_TEXT = _SAFE_LINES | {"[redacted]"}
_HUNK = re.compile(r"@@ -([0-9]{1,4})(?:,([0-9]{1,4}))? \+([0-9]{1,4})(?:,([0-9]{1,4}))? @@")
_NO_NEWLINE = r"\ No newline at end of file"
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
    ids = {}
    for path, old_oid, new_oid, _ in changes:
        if Path(path).suffix.casefold() not in _TYPES:
            continue
        limit, _ = _blob_limits(path)
        for oid in (old_oid, new_oid):
            if oid.strip(b"0"):
                ids[oid] = max(ids.get(oid, 0), limit)
    if not ids:
        return {}
    headers = _git(repo, "cat-file", "--batch-check", data=b"\n".join(ids) + b"\n",
                   output_limit=len(ids) * 128, deadline=deadline).splitlines()
    if len(headers) != len(ids):
        raise ValueError("Git blob headers incomplete")
    candidates = {}
    consumed = 0
    for oid, header in zip(ids, headers):
        fields = header.split()
        if len(fields) != 3 or fields[:2] != [oid, b"blob"] or not fields[2].isdigit():
            raise ValueError("invalid Git blob header")
        size = int(fields[2])
        if size <= ids[oid] and consumed + size <= _MAX_BATCH_BYTES:
            candidates[oid] = size
            consumed += size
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


def _blob_limits(path: str) -> tuple[int, int]:
    if path in _WORKBENCH_PATHS:
        return _WORKBENCH_BLOB_BYTES, _WORKBENCH_BLOB_LINES
    return _MAX_BLOB_BYTES, _MAX_BLOB_LINES


def _read_lines(blobs: dict[bytes, bytes], oid: bytes, path: str) -> list[str]:
    if not oid.strip(b"0"):
        return []
    data = blobs.get(oid)
    max_bytes, max_lines = _blob_limits(path)
    if data is None or len(data) > max_bytes or b"\0" in data or data.count(b"\n") >= max_lines:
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
                lines.append(_NO_NEWLINE)
            continue
        lines.append(line)
    return "\n".join(lines)


def _parallel_rows(diff: str) -> list[dict]:
    """Align removals and additions per hunk using only the public patch."""
    rows = []
    deleted, added = [], []
    old_number = new_number = 0

    def flush() -> None:
        for old, new in zip_longest(deleted, added, fillvalue=(None, None)):
            rows.append({"oldNumber": old[0], "oldText": old[1],
                         "newNumber": new[0], "newText": new[1]})
        deleted.clear()
        added.clear()

    for line in diff.split("\n")[2:]:
        if header := _HUNK.fullmatch(line):
            flush()
            old_number, new_number = int(header[1]), int(header[3])
        elif line.startswith("-"):
            deleted.append((old_number, line[1:]))
            old_number += 1
        elif line.startswith("+"):
            added.append((new_number, line[1:]))
            new_number += 1
    flush()
    return rows


def validate_unified_diff(value: object, *, path: str) -> bool:
    """Allow only the public Git headers, hunk coordinates and redacted lines."""
    if not isinstance(value, str) or len(value) > MAX_DIFF_BYTES:
        return False
    if not value:
        return True
    lines = value.removesuffix("\n").split("\n")
    if lines[0].startswith("--- "):
        if (len(lines) < 3 or lines[0] not in (f"--- a/{path}", "--- /dev/null")
                or lines[1] not in (f"+++ b/{path}", "+++ /dev/null")):
            return False
        lines = lines[2:]
    if not _HUNK.fullmatch(lines[0]):
        return False
    _, max_lines = _blob_limits(path)
    for line in lines:
        if header := _HUNK.fullmatch(line):
            if any(int(number) > max_lines for number in header.groups() if number is not None):
                return False
        elif line != _NO_NEWLINE and (line[:1] not in ("+", "-", " ") or line[1:] not in _PUBLIC_LINE_TEXT):
            return False
    return True


def validate_diff_rows(value: object, *, path: str = "") -> bool:
    """Reject unbounded rows and any text outside the public line alphabet."""
    _, max_lines = _blob_limits(path)
    if not isinstance(value, list) or len(value) > 2 * max_lines:
        return False
    previous = {"old": 0, "new": 0}
    for row in value:
        if not isinstance(row, dict) or set(row) != {"oldNumber", "oldText", "newNumber", "newText"}:
            return False
        if row["oldNumber"] is None and row["newNumber"] is None:
            return False
        for side in ("old", "new"):
            number, body = row[side + "Number"], row[side + "Text"]
            if number is None and body is None:
                continue
            if (type(number) is not int or not previous[side] < number <= max_lines
                    or not isinstance(body, str) or body not in _PUBLIC_LINE_TEXT):
                return False
            previous[side] = number
    return True


def _json_size(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":")))


def _file_metadata(path: str, status: str, index: int) -> dict:
    public = path if path in _WORKBENCH_PATHS else f"FILE-{index:02d}"
    suffix = Path(path).suffix.casefold()
    if path not in _WORKBENCH_PATHS and suffix in _TYPES:
        public += suffix
    return {"path": public, "diff": "", "status": status, "content": "omitted", "rows": []}


def project_git_diff(repo: Path, base: str, commit: str, *,
                     deadline: float | None = None) -> tuple[list[dict], bool]:
    if (len(base) != len(commit)
            or any(not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", oid) for oid in (base, commit))):
        raise ValueError("unverified Git range")
    if deadline is None:
        deadline = monotonic() + _GIT_SECONDS
    parents = _git(repo, "rev-list", "--parents", "--max-count=1", commit, "--",
                   output_limit=256, deadline=deadline)
    if parents.split() != [commit.encode("ascii"), base.encode("ascii")]:
        raise ValueError("handback commit does not descend directly from its frozen base")
    try:
        changes = list(islice(_changes(repo, base, commit, deadline), MAX_FILES + 1))
    except GitOutputLimitError:
        return [], True
    truncated = len(changes) > MAX_FILES
    changes = changes[:MAX_FILES]
    blobs = _batch_blobs(repo, changes, deadline)
    files = [_file_metadata(path, status, index) for index, (path, _, _, status) in enumerate(changes, 1)]
    previews = [(item, change) for item, change in zip(files, changes)
                if Path(change[0]).suffix.casefold() in _TYPES]
    # Reserve every path/status entry first so one large file cannot hide later files.
    budget = MAX_DIFF_BYTES - _DIFF_ENVELOPE_BYTES - _json_size(files)
    for index, (item, (path, old_id, new_id, status)) in enumerate(previews):
        if monotonic() >= deadline:
            raise OSError("Git diff deadline expired")
        try:
            before = _read_lines(blobs, old_id, path)
            after = _read_lines(blobs, new_id, path)
        except (GitOutputLimitError, UnicodeError):
            truncated = True
            continue
        diff = _redacted_patch(before, after, item["path"], status)
        preview = dict(item, diff=diff, content="redacted")
        cost = _json_size(preview) - _json_size(item)
        # Split remaining capacity between remaining text files and carry unused space forward.
        allowance = budget // (len(previews) - index)
        if cost > allowance:
            truncated = True
            continue
        rows = []
        for row in _parallel_rows(diff):
            row_cost = _json_size(row) + bool(rows)
            if cost + row_cost > allowance:
                truncated = True
                break
            rows.append(row)
            cost += row_cost
        item.update(diff=diff, content="redacted", rows=rows)
        budget -= cost
    return files, truncated


def read_sealed_diff(service, conn, task_ref: str, role: str | None = None, *,
                     card_id: str | None = None, readable: bool = False, file: str | None = None) -> dict:
    deadline = monotonic() + _GIT_SECONDS
    task_ids = [row[0] for row in conn.execute("SELECT task_id FROM tasks WHERE source='real'")
                if _public_ref("TASK", row[0]) == task_ref]
    unavailable = {"ok": False, "code": "board_diff_not_ready"}
    if len(task_ids) != 1:
        return unavailable
    task_id = task_ids[0]
    from .dispatch_pool import PASS_STATES, _ordered_cards, _require_handback
    from .shared_task_start import approved_card

    pool_card = None
    approved = approved_card(conn, task_id) if readable or card_id is not None or service._production_mode else None
    if approved and "cards" in approved["draft"]:
        draft = approved["draft"]
        selected = [card for card in _ordered_cards(conn, task_id, draft) if card["state"] in PASS_STATES
                    and (card["cardId"] == card_id if card_id is not None else card["assignedRole"] == role)]
        if len(selected) > 1:
            return {"ok": False, "code": "diff_card_selector_required", "cards": [c["cardId"] for c in selected]}
        if not selected:
            return unavailable
        pool_card = selected[0]
        run = conn.execute(
            "SELECT execution_task_id,role,receipt_id,commit_sha,outcome_state FROM dispatch_pool_runs "
            "WHERE task_id=? AND card_id=? AND run_key=?",
            (task_id, pool_card["cardId"], pool_card["runKey"]),
        ).fetchone()
        if not run or not run[0] or (run[1], run[4]) != (pool_card["assignedRole"], pool_card["state"]):
            return unavailable
        task_id, role, receipt_id, commit, _ = run
        _require_handback(conn, task_id, draft, role, receipt_id, commit, pool_card["runKey"])
    elif card_id is not None or (role == "codex" and not readable):
        return unavailable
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
    if pool_card is not None:
        acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
    else:
        acl.verify(root, writable=False, expected_root=frozen)
    service._assert_pinned_worktree(attempt, receipt)
    projector = project_git_diff
    if readable:
        from .readable_diff import project_readable_diff

        projector = project_readable_diff
    try:
        files, truncated = projector(Path(meta["staging_repo"]), meta["base"], meta["commit"],
                                     deadline=deadline, **({"file": file} if file is not None else {}))
    except FileNotFoundError as exc:
        if str(exc) != "diff_file_not_found":
            raise
        return {"ok": False, "code": "diff_file_not_found"}
    return {"ok": True, "taskRef": task_ref, "role": role, "files": files, "truncated": truncated,
            **({"cardId": pool_card["cardId"]} if pool_card else {})}
