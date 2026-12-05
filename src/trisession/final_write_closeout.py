"""Reconcile write access after an independently accepted production handback."""
from __future__ import annotations

import json
from pathlib import Path

from .core import DomainError, canonical, digest, utcnow
from .headless_coordinator import require_completed
from .intent_signing import verify_receipt
from .shared_final import verify_shared_final_decision
from .shared_final_approvals import decision_status
from .worktree_acl import hold_closed_file


def _verify_summary(service, conn, deployment, attempt, receipt, item, lead):
    from .admin_auth import verify_protected_path

    role, task_id = attempt["role"], attempt["task_id"]
    root = service._shared_codex_summary_root(deployment)
    if role != lead or Path(attempt["target_workspace"]) != root:
        raise ValueError("summary does not belong to the accepted lead")
    service._assert_frozen_workspace_identity(attempt, str(root))
    steps = conn.execute(
        "SELECT step_id,result_json FROM shared_pilot_steps WHERE task_id=? "
        "AND action='codex_handback' AND state='committed'", (task_id,),
    ).fetchall()
    if len(steps) != 1:
        raise ValueError("summary step is not unique")
    step_id, raw = steps[0]
    result = json.loads(raw)
    if (result.get("taskId") != task_id or result.get("ok") is not True
            or result.get("origin") != f"coordinator_aggregate_not_{lead}_session"
            or str(result.get("attempt")) != str(item["attempt"])):
        raise ValueError("summary step does not match the accepted attempt")
    artifact, = json.loads(receipt["artifacts_json"])
    path = root / f"{task_id}-{step_id}.json"
    if (path.parent != root or not verify_protected_path(
            path, service_sid=deployment["service_sid"], private=True, exact_trust=True)
            or Path(artifact["path"]).resolve(strict=True) != path.resolve(strict=True)):
        raise ValueError("summary artifact is outside protected storage")
    with hold_closed_file(path):
        if service._receipt_artifact_drift(role, receipt):
            raise ValueError("summary artifact differs")


def verify_accepted_attempt(service, conn, deployment, approval, attempt, *, accepted_history=False):
    task_id, role, number = (attempt[key] for key in ("task_id", "role", "attempt_no"))
    summary = json.loads(approval["summary_json"])
    card = json.loads(approval["card_json"])
    request_id = approval["request_id"]
    if (summary["task_id"] != task_id or summary["deployment_id"] != deployment["deployment_id"]
            or summary["ledger_id"] != deployment["ledger_instance_id"]
            or summary["evidence_sha256"] != approval["evidence_sha256"]
            or service._acceptance_evidence_digest(conn, task_id, accepted_history=accepted_history) != approval["evidence_sha256"]
            or decision_status(conn, request_id, card["displayedDigest"]) != "committed"):
        raise ValueError("accepted evidence differs")
    proof_row = conn.execute(
        "SELECT proof_json FROM consumed_grants WHERE nonce=? AND action='accept_task' AND role='codex'",
        (approval["consumed_nonce"],),
    ).fetchone()
    if not proof_row:
        raise ValueError("independent signature is missing")
    proof = json.loads(proof_row[0])
    key = deployment["trusted_issuers"]["codex-independent"]["acceptor_p256"]
    statement = json.loads(approval["statement_json"])
    grant = dict(proof["grant"])
    signature = grant.pop("signature")
    verify_shared_final_decision(
        {"state": approval["state"], "decisionAt": approval["approved_at"], "summary": summary, "card": card},
        statement, now=approval["used_at"],
    )
    if (proof["public_key"] != key or statement != grant
            or statement["nonce"] != approval["consumed_nonce"]
            or not verify_receipt(key, canonical(statement).encode("utf-8"), signature)):
        raise ValueError("independent signature differs")
    item, = [item for item in summary["branches"] if item["role"] == role and str(item["attempt"]) == str(number)]
    reviewed = conn.execute(
        "SELECT 1 FROM branches b JOIN tasks t ON t.task_id=b.task_id "
        "JOIN receipts r ON r.task_id=b.task_id AND r.role=b.role AND r.attempt_no=b.current_attempt "
        "WHERE t.task_id=? AND t.status='accepted' AND t.acceptance_state='accepted' "
        "AND b.role=? AND b.current_attempt=? AND b.status='reviewed' AND b.review_state='accepted' "
        "AND b.handback_state='final' AND r.receipt_id=? AND r.handback_id=? "
        "AND r.kind='review' AND r.state='accepted' AND r.source='real'",
        (task_id, role, number, item["review_id"], item["handback_id"]),
    ).fetchone()
    if not reviewed:
        raise ValueError("current accepted review differs")
    receipt = conn.execute(
        "SELECT * FROM receipts WHERE receipt_id=? AND task_id=? AND role=? AND attempt_no=? "
        "AND source='real' AND kind='handback' AND state='accepted'",
        (item["handback_id"], task_id, role, number),
    ).fetchone()
    if not receipt:
        raise ValueError("accepted handback is missing")
    receipt = dict(receipt)
    content = {"refs": json.loads(receipt["refs"]), "artifacts": json.loads(receipt["artifacts_json"]),
               "evidence": json.loads(receipt["evidence_json"]), "assertions": json.loads(receipt["assertions_json"])}
    if digest(content) != receipt["content_sha256"]:
        raise ValueError("accepted handback content differs")
    if item["commit_sha"]:
        service._assert_pinned_worktree(attempt, receipt)
        meta = json.loads(attempt["worktree_json"])
        artifact, = content["artifacts"]
        if meta["commit"] != item["commit_sha"] or artifact["sha256"] != item["artifact_sha256"]:
            raise ValueError("signed worktree or artifact differs")
        if meta.get("execution_origin") == "headless_cli":
            require_completed(attempt)
        path, acl, frozen = service._manual_worktree_acl(attempt)
        acl.verify(path, writable=False, expected_root=frozen, require_no_write_handles=True)
        if service._receipt_artifact_drift(role, receipt):
            raise ValueError("sealed artifact differs")
        return "worktree_acl_and_handles"
    if attempt.get("worktree_json") and json.loads(attempt["worktree_json"]):
        raise ValueError("summary cannot close a writer worktree")
    _verify_summary(service, conn, deployment, attempt, receipt, item, summary.get("leadRole", "codex"))
    return "protected_coordinator_summary"


def reconcile(service, deployment):
    """Close only signed, terminal attempts with current physical write evidence.

    Called by the coordinator while it owns the store and operation locks.
    Keep the original host and child stop fields, which describe other evidence.
    """
    if service.source != "real":
        return
    with service.store.connect() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='final_acceptance_approvals'").fetchone():
            return
        attempts = conn.execute(
            "SELECT a.*, f.request_id AS final_request FROM attempts a JOIN tasks t ON t.task_id=a.task_id "
            "JOIN final_acceptance_approvals f ON f.task_id=t.task_id AND f.used=1 AND f.result_kind='accepted' "
            "JOIN branches b ON b.task_id=a.task_id AND b.role=a.role AND b.current_attempt=a.attempt_no "
            "WHERE t.status='accepted' AND t.acceptance_state='accepted' "
            "AND f.deployment_id=? AND f.ledger_id=? "
            "AND a.state='handed_back' AND a.write_state='writing' ORDER BY a.task_id,a.role",
            (deployment["deployment_id"], deployment["ledger_instance_id"]),
        ).fetchall()
    for row in attempts:
        attempt = dict(row)
        task_id, role, number = (attempt[key] for key in ("task_id", "role", "attempt_no"))
        request_id = attempt.pop("final_request")
        try:
            meta = json.loads(attempt["worktree_json"] or "{}")
        except (TypeError, ValueError):
            continue
        basis = "worktree_acl_and_handles" if meta else "protected_coordinator_summary"
        closed = dict(attempt, write_state="closed", updated_at=utcnow(),
                      _write_closeout={"evidence": basis, "final_approval": request_id})

        def verify(conn):
            fresh = conn.execute("SELECT * FROM attempts WHERE task_id=? AND role=? AND attempt_no=?",
                                 (task_id, role, number)).fetchone()
            if not fresh or dict(fresh) != attempt:
                raise ValueError("attempt changed")
            approval, = conn.execute(
                "SELECT * FROM final_acceptance_approvals WHERE task_id=? AND deployment_id=? AND ledger_id=? "
                "AND used=1 AND result_kind='accepted'",
                (task_id, deployment["deployment_id"], deployment["ledger_instance_id"]),
            ).fetchall()
            if approval["request_id"] != request_id:
                raise ValueError("final approval changed")
            if verify_accepted_attempt(service, conn, deployment, approval, attempt) != basis:
                raise ValueError("closeout evidence kind changed")

        # Verify inside the same write transaction. A failed probe leaves the old lock intact.
        try:
            service._record("attempt.write_access_closed", rows={"attempts": closed},
                            task_id=task_id, role=role, actor="coordinator",
                            consume_proof=False, extra_tx=verify)
        except (DomainError, OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
