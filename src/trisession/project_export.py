"""Return only signed, reviewed commits from the approved project's staging repository."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import re
import tempfile
from time import monotonic

from .attempt_worktree import GitOutputLimitError, _git, _ref
from .core import DomainError, EXIT_BLOCKED
from .dispatch_spec import CARD_ID
from .final_write_closeout import verify_accepted_attempt
from .shared_task_start import approved_card
from .snapshot import _public_ref


# JSON/base64 must fit both the existing protected pipe and HTTP limits (4 MiB).
MAX_BUNDLE_BYTES = 2 * 1024 * 1024
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_RECEIPT_NAME = re.compile(rb"^teamup-headless-[a-f0-9]{20}\.json$")


def _refused(code="project_export_unverified"):
    return DomainError(code, "仅可导出本桌面已签终验的项目分支", exit_code=EXIT_BLOCKED)


def _strip_receipt_commits(repo: Path, base: str, heads: dict[str, str], deadline: float) -> tuple[Path, dict[str, str], tempfile.TemporaryDirectory | None]:
    """Build receipt-free delivery commits in an isolated temp bare repo without mutating staging."""
    base_raw = _git(repo, "ls-tree", "-z", base, deadline=deadline, output_limit=2 * 1024 * 1024)
    base_names: set[bytes] = set()
    for entry in base_raw.split(b"\0"):
        if entry:
            _, sep, name = entry.partition(b"\t")
            if sep:
                base_names.add(name)

    clean_entries: dict[str, tuple[str, list[bytes], bytes, bool]] = {}
    any_strip = False
    for ref, commit in heads.items():
        raw_tree = _git(repo, "ls-tree", "-z", commit, deadline=deadline, output_limit=2 * 1024 * 1024)
        entries = [entry for entry in raw_tree.split(b"\0") if entry]
        kept, removed = [], []
        for entry in entries:
            meta, sep, name = entry.partition(b"\t")
            if not sep:
                raise _refused()
            mode_parts = meta.split(b" ", 2)
            is_blob = len(mode_parts) >= 2 and mode_parts[0] in (b"100644", b"100755") and mode_parts[1] == b"blob"
            # Only strip newly added top-level internal receipt blobs absent from base.
            if is_blob and name not in base_names and _RECEIPT_NAME.fullmatch(name):
                removed.append(name)
            else:
                kept.append(entry)
        strip_ref = bool(removed)
        if strip_ref:
            any_strip = True
        msg = _git(repo, "show", "-s", "--format=%B", commit, deadline=deadline, output_limit=4096) if strip_ref else b""
        clean_entries[ref] = (commit, kept, msg[:3500], strip_ref)
    if not any_strip:
        return repo, dict(heads), None
    scratch_parent = repo.parent if repo.parent.is_dir() else None
    temp_dir = tempfile.TemporaryDirectory(prefix=".teamup-clean-export-", dir=scratch_parent, ignore_cleanup_errors=True)
    try:
        clean_repo = Path(temp_dir.name)
        init_args = ["init", "--bare", "--quiet"]
        if len(base) == 64:
            init_args.append("--object-format=sha256")
        _git(clean_repo, *init_args, deadline=deadline, output_limit=4096)
        obj_dir = (repo / "objects") if (repo / "objects").is_dir() else (repo / ".git" / "objects")
        if not obj_dir.is_dir():
            raise _refused()
        (clean_repo / "objects" / "info" / "alternates").write_bytes(
            (obj_dir.resolve().as_posix() + "\n").encode("utf-8"),
        )
        base_tree = _git(clean_repo, "rev-parse", "--verify", f"{base}^{{tree}}", deadline=deadline, output_limit=256).decode("ascii").strip()
        clean_heads: dict[str, str] = {}
        for ref, (orig_commit, kept, msg, strip_ref) in clean_entries.items():
            if not strip_ref:
                _git(clean_repo, "update-ref", ref, orig_commit, deadline=deadline, output_limit=256)
                clean_heads[ref] = orig_commit
                continue
            payload = (b"\0".join(kept) + b"\0") if kept else b""
            if deadline - monotonic() <= 0:
                raise OSError("export deadline expired")
            new_tree = _git(clean_repo, "mktree", "-z", data=payload, deadline=deadline).decode("ascii").strip()
            if not _OID.fullmatch(new_tree) or new_tree == base_tree:
                raise _refused()
            # Verify the stripped tree differs from the signed commit ONLY by removing newly added receipt blobs.
            delta = _git(clean_repo, "diff-tree", "--no-renames", "--raw", "-z", orig_commit, new_tree, deadline=deadline, output_limit=65536)
            parts = [p for p in delta.split(b"\0") if p]
            if not parts or len(parts) % 2 != 0:
                raise _refused()
            for idx in range(0, len(parts), 2):
                meta_toks = parts[idx].split()
                status_tok = meta_toks[-1] if meta_toks else b""
                old_mode = meta_toks[0].lstrip(b":") if meta_toks else b""
                if (status_tok != b"D" or old_mode not in (b"100644", b"100755")
                        or parts[idx + 1] in base_names or not _RECEIPT_NAME.fullmatch(parts[idx + 1])):
                    raise _refused()
            new_commit = _git(
                clean_repo, "commit-tree", new_tree, "-p", base,
                data=msg or f"Team up delivery {ref}\n".encode("utf-8"),
                deadline=deadline, output_limit=256,
            ).decode("ascii").strip()
            if not _OID.fullmatch(new_commit):
                raise _refused()
            _git(clean_repo, "update-ref", ref, new_commit, deadline=deadline, output_limit=256)
            clean_heads[ref] = new_commit
        return clean_repo, clean_heads, temp_dir
    except Exception:
        try:
            temp_dir.cleanup()
        except OSError:
            pass
        raise


def _incremental_bundle(repo: Path, base: str, heads: dict[str, str]) -> tuple[bytes, dict[str, str]]:
    deadline = monotonic() + 20
    if not heads or not _OID.fullmatch(base):
        raise _refused()
    for ref, commit in heads.items():
        if not _OID.fullmatch(commit) or _ref(ref.removeprefix("refs/heads/")) != ref:
            raise _refused()
        parents = _git(repo, "rev-list", "--parents", "-1", ref, "--", deadline=deadline, output_limit=256)
        if parents.split() != [commit.encode("ascii"), base.encode("ascii")]:
            raise _refused()
    bundle_repo, export_heads, temp_dir = _strip_receipt_commits(repo, base, heads, deadline)
    try:
        # Negative revision excludes the business repository's prior history.
        try:
            bundle = _git(bundle_repo, "bundle", "create", "-", "^" + base, *sorted(export_heads),
                          output_limit=MAX_BUNDLE_BYTES, deadline=deadline)
        except GitOutputLimitError:
            raise _refused("project_export_too_large") from None
        header, sep, pack = bundle.partition(b"\n\n")
        if not sep or not pack.startswith(b"PACK"):
            raise _refused()
        refs = {}
        prerequisites = set()
        for line in header.splitlines()[1:]:
            if line.startswith(b"-"):
                prerequisites.add(line[1:].split(maxsplit=1)[0])
            elif not line.startswith(b"@"):
                oid, name = line.decode("ascii").split(" ", 1)
                refs[name] = oid
        if refs != export_heads or prerequisites != {base.encode("ascii")}:
            raise _refused()
        return bundle, export_heads
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def export_project_bundle(service, req, session, deployment):
    from .core import project_staging_path

    task_ref = req.get("task_id")
    role = req.get("role")
    card_id = req.get("card")
    if (not {"op", "task_id"} <= req.keys() <= {"op", "task_id", "role", "card"}
            or ("role" in req and "card" in req)
            or service.source != "real" or not isinstance(task_ref, str)
            or not re.fullmatch(r"TASK-[A-F0-9]{8}|T-[A-Za-z0-9-]{1,80}", task_ref)
            or ("role" in req and (not isinstance(role, str) or not re.fullmatch(r"[a-z]{1,16}", role)))
            or ("card" in req and (not isinstance(card_id, str) or not CARD_ID.fullmatch(card_id)))):
        raise _refused("project_export_invalid")
    with service.store.connect() as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='final_acceptance_approvals'").fetchone():
            raise _refused("project_export_not_ready")
        rows = conn.execute(
            "SELECT f.task_id,f.request_id FROM final_acceptance_approvals f JOIN tasks t ON f.task_id=t.task_id "
            "JOIN shared_task_drafts d ON d.task_id=t.task_id "
            "WHERE t.source='real' AND t.status='accepted' AND t.acceptance_state='accepted' "
            "AND f.used=1 AND f.result_kind='accepted' AND f.deployment_id=? AND f.ledger_id=? "
            "AND d.state='committed' AND d.desktop_session=?",
            (deployment["deployment_id"], deployment["ledger_instance_id"], session),
        )
        matches = [row for row in rows if task_ref in (row["task_id"], _public_ref("TASK", row["task_id"]))]
        if len(matches) != 1:
            raise _refused("project_export_not_ready")
        approval = conn.execute("SELECT * FROM final_acceptance_approvals WHERE request_id=?",
                                (matches[0]["request_id"],)).fetchone()
        task_id = approval["task_id"]
        start = approved_card(conn, task_id)
        if not start:
            raise _refused("project_export_repo_unbound")
        draft = start["draft"]
        base = start["baseCommit"]
        summary = json.loads(approval["summary_json"])
        if (draft.get("baseCommit") != base or draft.get("projectWorkspace") != start.get("projectWorkspace")
                or not draft.get("blueprintDigest") or summary.get("blueprintDigest") != draft["blueprintDigest"]):
            raise _refused()
        if start.get("projectWorkspace"):
            repo = project_staging_path(deployment, draft["projectId"])
        elif "cards" in draft:
            repo = Path(deployment["attempt_worktree"]["staging_repo"])
        else:
            raise _refused("project_export_repo_unbound")
        heads = {}
        if "cards" in draft:
            from .dispatch_pool import PASS_STATES
            from .pool_runtime import verify_final_worktrees

            lead = conn.execute(
                "SELECT * FROM attempts WHERE task_id=? AND role=? AND attempt_no='1' AND state='handed_back'",
                (task_id, draft.get("leadRole", "codex")),
            ).fetchone()
            if not lead or verify_accepted_attempt(
                    service, conn, deployment, approval, dict(lead), accepted_history=True,
            ) != "protected_coordinator_summary":
                raise _refused()
            material = verify_final_worktrees(service, conn, task_id, draft, accepted_history=True)
            if material != summary.get("poolFinal"):
                raise _refused()
            for item in material["cards"]:
                if (item["state"] not in PASS_STATES or (card_id is not None and item["cardId"] != card_id)
                        or (role is not None and item["role"] != role)):
                    continue
                leaf = conn.execute("SELECT worktree_json FROM attempts WHERE task_id=? AND role=? AND attempt_no='1'",
                                    (item["executionTaskId"], item["role"])).fetchone()
                branch = f"teamup/{item['executionTaskId']}/{item['role']}/a1"
                meta = json.loads(leaf["worktree_json"])
                if meta["branch"] != branch or Path(meta["staging_repo"]) != repo:
                    raise _refused()
                heads[_ref(branch)] = item["commit"]
        elif card_id is not None:
            raise _refused("project_export_card_not_found")
        for item in summary["branches"]:
            if not item["commit_sha"] or (role is not None and item["role"] != role):
                continue
            attempt = conn.execute(
                "SELECT * FROM attempts WHERE task_id=? AND role=? AND attempt_no=? "
                "AND state='handed_back' AND write_state IN ('closed','stopped')",
                (task_id, item["role"], str(item["attempt"])),
            ).fetchone()
            if not attempt:
                raise _refused()
            meta = json.loads(attempt["worktree_json"])
            branch = f"teamup/{task_id}/{item['role']}/a{item['attempt']}"
            if (meta.get("branch") != branch or meta.get("base") != base or meta.get("commit") != item["commit_sha"]
                    or Path(meta.get("staging_repo", "")) != repo):
                raise _refused()
            # Read-only verification also checks the consumed P-256 proof, signed
            # review and handback, pinned Git tree, artifact bytes and NTFS state.
            if verify_accepted_attempt(service, conn, deployment, approval, dict(attempt),
                                       accepted_history=True) != "worktree_acl_and_handles":
                raise _refused()
            heads[_ref(branch)] = item["commit_sha"]
        if not heads:
            raise _refused("project_export_card_not_found" if card_id is not None else "project_export_role_not_found")
        result, exported_heads = _incremental_bundle(repo, base, heads)
    return {"ok": True, "bundleBase64": base64.b64encode(result).decode("ascii"),
            "sha256": hashlib.sha256(result).hexdigest(), "refs": exported_heads, "signedCommits": heads}
