"""Narrow read-only sealed bake-off proposal projection anchored in coordinator evidence."""
from __future__ import annotations

import json
from pathlib import Path
import re
from time import monotonic
from typing import Any

from . import readable_diff
from .attempt_worktree import GitOutputLimitError
from .core import digest
from .shared_diff import _public_ref

BAKEOFF_PATH_RE = re.compile(r"^docs/proposals/bakeoff-([0-9a-f]{8})-([a-z0-9_-]+)\.md$")
_MAX_CONTENT_CHARS = 4000
_GIT_SECONDS = 12.0


def detect_bound_bakeoff(service, conn, task_id: str) -> dict[str, Any] | None:
    """Use the committed start card for authors, then check every exact proposal path."""
    from .lead_router import derive_bakeoff_authors
    from .shared_task_start import approved_card

    if not task_id or task_id == "no-task":
        return None
    card = approved_card(conn, task_id)
    if not card or card["draft"].get("taskKind") != "bakeoff":
        return None
    draft = card["draft"]
    plan = service.plan(task_id)
    if plan != draft["plan"]:
        return None
    lead = draft.get("leadRole", "codex")
    paths = {row["participant"]: row["exclusive_paths"] for row in plan if row.get("exclusive_paths")}
    participants = derive_bakeoff_authors(plan, lead_role=lead, exclusive_paths=paths)
    if len(participants) < 2:
        return None
    worker_paths = {role: paths[role] for role in participants}
    round_hashes: set[str] = set()
    for role in participants:
        paths = worker_paths.get(role) or []
        if len(paths) != 1:
            return None
        m = BAKEOFF_PATH_RE.fullmatch(paths[0])
        if m is None or m.group(2) != role:
            return None
        round_hashes.add(m.group(1))
    if len(round_hashes) != 1:
        return None
    return {
        "enabled": True,
        "participants": participants,
        "proposalPaths": worker_paths,
    }


def _reconstruct_content_text(file_item: dict[str, Any]) -> str:
    unified = str(file_item.get("unified") or "")
    if unified:
        lines: list[str] = []
        for line in unified.splitlines():
            if line.startswith(("diff ", "index ", "--- ", "+++ ", "@@ ", "\\")):
                continue
            if line.startswith("+"):
                lines.append(line[1:])
            elif line.startswith(" "):
                lines.append(line[1:])
        return "\n".join(lines)[:_MAX_CONTENT_CHARS]
    rows = file_item.get("rows")
    if isinstance(rows, list):
        lines = [
            str(r["newText"])
            for r in rows
            if isinstance(r, dict) and isinstance(r.get("newText"), str)
        ]
        return "\n".join(lines)[:_MAX_CONTENT_CHARS]
    return ""


def read_sealed_bakeoff_proposals(
    service,
    conn,
    task_ref: str,
    *,
    roles: list[str] | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Read ONLY whitelisted, handed-back, sealed proposal files for a bound bake-off task."""
    if not isinstance(task_ref, str) or not re.fullmatch(r"TASK-[0-9A-F]{8}", task_ref):
        return {"ok": False, "code": "bad_task_ref"}
    task_ids = [
        row[0]
        for row in conn.execute("SELECT task_id FROM tasks WHERE source='real'")
        if _public_ref("TASK", row[0]) == task_ref
    ]
    if len(task_ids) != 1:
        return {"ok": False, "code": "bakeoff_task_not_found"}
    task_id = task_ids[0]
    bound = detect_bound_bakeoff(service, conn, task_id)
    if bound is None:
        return {"ok": False, "code": "not_a_bakeoff_task"}

    participants = list(bound["participants"])
    if roles is not None:
        if (
            not isinstance(roles, list)
            or not roles
            or any(not isinstance(r, str) or r.strip().lower() not in participants for r in roles)
        ):
            return {"ok": False, "code": "invalid_bakeoff_roles"}
        selected_roles = list(dict.fromkeys(r.strip().lower() for r in roles))
    else:
        selected_roles = participants

    dl = deadline if deadline is not None else (monotonic() + _GIT_SECONDS)
    proposals: dict[str, dict[str, Any]] = {}

    for role in selected_roles:
        expected_paths = list(bound["proposalPaths"][role])
        pending_entry = {
            "role": role,
            "state": "pending",
            "returned": False,
            "diffMode": "pending",
            "receipts": [],
            "expectedPaths": expected_paths,
            "files": [],
        }
        branch = conn.execute(
            "SELECT current_attempt, handback_state FROM branches WHERE task_id=? AND role=?",
            (task_id, role),
        ).fetchone()
        if not branch or branch["handback_state"] != "final" or int(branch["current_attempt"]) < 1:
            proposals[role] = pending_entry
            continue
        key = (task_id, role, branch["current_attempt"])
        attempt_row = conn.execute(
            "SELECT * FROM attempts WHERE task_id=? AND role=? AND attempt_no=? AND state='handed_back'",
            key,
        ).fetchone()
        receipt_rows = conn.execute(
            "SELECT * FROM receipts WHERE task_id=? AND role=? AND attempt_no=? "
            "AND source='real' AND kind='handback' AND state='accepted' LIMIT 2",
            key,
        ).fetchall()
        if not attempt_row or not attempt_row["worktree_json"] or len(receipt_rows) != 1:
            proposals[role] = pending_entry
            continue

        attempt = dict(attempt_row)
        receipt = dict(receipt_rows[0])
        try:
            refs = json.loads(receipt["refs"])
            meta = json.loads(attempt["worktree_json"])
            expected_branch = f"teamup/{task_id}/{role}/a{branch['current_attempt']}"
            if (
                not isinstance(meta, dict)
                or not isinstance(refs, dict)
                or refs.get("worktree") != meta
                or meta.get("branch") != expected_branch
                or receipt["receipt_id"] != receipt["handback_id"]
                or service._historical_digest_gaps(receipt)
                or receipt["content_sha256"] != digest(
                    {
                        "refs": refs,
                        "evidence": json.loads(receipt["evidence_json"]),
                        "artifacts": json.loads(receipt["artifacts_json"]),
                        "assertions": json.loads(receipt["assertions_json"]),
                    }
                )
            ):
                proposals[role] = pending_entry
                continue
            root, acl, frozen = service._manual_worktree_acl(attempt)
            if root.parent != Path(meta["worktree_parent"]) or not re.fullmatch(r"[a-f0-9]{32}", root.name):
                proposals[role] = pending_entry
                continue
            acl.verify(root, writable=False, expected_root=frozen)
            service._assert_pinned_worktree(attempt, receipt)
        except Exception:
            proposals[role] = pending_entry
            continue

        if monotonic() >= dl:
            return {"ok": False, "code": "bakeoff_projection_timeout"}

        allowed_set = set(expected_paths)
        projected_files: list[dict[str, Any]] = []
        truncated = False
        try:
            diff_files, truncated = readable_diff.project_readable_diff(
                Path(meta["staging_repo"]),
                meta["base"],
                meta["commit"],
                deadline=dl,
            )
            for item in diff_files:
                rel_path = str(item.get("path") or "").strip()
                if rel_path not in allowed_set:
                    continue
                suffix = Path(rel_path).suffix.casefold()
                raw_content = _reconstruct_content_text(item)
                redacted_content, ambig = readable_diff._redact_document_checked(
                    raw_content, suffix=suffix
                )
                redacted_unified, u_ambig = readable_diff._redact_document_checked(
                    str(item.get("unified") or ""), suffix=suffix
                )
                if ambig or u_ambig:
                    redacted_content = ""
                    redacted_unified = ""
                    truncated = True
                projected_files.append(
                    {
                        "path": rel_path,
                        "status": str(item.get("status") or "modified"),
                        "unified": redacted_unified,
                        "contentText": redacted_content[:_MAX_CONTENT_CHARS],
                        "rows": [],
                        "truncated": bool(item.get("truncated", False) or ambig or u_ambig),
                    }
                )
        except (ValueError, TypeError, GitOutputLimitError, OSError):
            projected_files = []
            truncated = True

        if (truncated or [f["path"] for f in projected_files] != expected_paths
                or any(f["truncated"] or not f["contentText"].strip() or f["status"] == "deleted"
                       for f in projected_files)):
            proposals[role] = pending_entry
            continue
        proposals[role] = {
            "role": role,
            "state": "handed-back",
            "returned": True,
            "diffMode": "sealed_bakeoff_readable",
            "receipts": [{"kind": "returned", "publicRef": _public_ref("RCP", receipt["receipt_id"])}],
            "expectedPaths": expected_paths,
            "files": projected_files,
            "truncated": bool(truncated),
        }

    return {
        "ok": True,
        "taskRef": task_ref,
        "participants": participants,
        "proposals": proposals,
    }
