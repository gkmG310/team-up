"""Coordinator ledger state for work cards approved as one batch."""
from __future__ import annotations

import json
import re

from .core import digest
from .dispatch_spec import POOL_ROLES, normalize_dispatch_pool, paths_overlap


PASS_STATES = frozenset(("passed", "rescued_passed"))
REWORK_CODES = frozenset((
    "verify_hook_failed", "verify_hook_timeout", "headless_write_scope_mismatch",
    "headless_no_project_changes", "headless_cli_failed",
))
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_RUN = re.compile(r"[a-f0-9]{64}")
_CLI_EXIT = re.compile(r"headless_cli_exit_[1-9][0-9]{0,9}")
_EXECUTION_TASK = re.compile(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}")
_ACTIVE = ("executing", "rescuing")


def _require_transaction(conn):
    if not conn.in_transaction or conn.execute("PRAGMA query_only").fetchone()[0]:
        raise ValueError("pool_write_transaction_required")


def _definitions(approved):
    pool = normalize_dispatch_pool(approved)
    if not pool or any(approved.get(key) != value for key, value in pool.items()):
        raise ValueError("pool_approval_changed")
    return pool, digest(approved)


def initialize(conn, task_id, approved):
    """Insert the card rows in the transaction that commits the approved start."""
    _require_transaction(conn)
    pool, digest = _definitions(approved)
    conn.execute("CREATE TABLE IF NOT EXISTS dispatch_pool_approvals (task_id TEXT PRIMARY KEY, digest TEXT NOT NULL)")
    conn.execute("INSERT INTO dispatch_pool_approvals VALUES (?,?)", (task_id, digest))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS dispatch_pool_cards (
            task_id TEXT NOT NULL, card_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('queued','executing','passed','failed_exhausted',
                                               'rescuing','rescued_passed','rescue_failed')),
            role TEXT, attempt INTEGER NOT NULL CHECK(attempt BETWEEN 0 AND 3),
            run_key TEXT, reason TEXT,
            PRIMARY KEY(task_id,card_id), UNIQUE(task_id,ordinal), UNIQUE(task_id,run_key)
        )"""
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS dispatch_pool_one_active_role ON dispatch_pool_cards(task_id,role) "
        "WHERE state IN ('executing','rescuing')"
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS dispatch_pool_runs (
            task_id TEXT NOT NULL, card_id TEXT NOT NULL, run_key TEXT NOT NULL UNIQUE, role TEXT NOT NULL,
            attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 3),
            rescue INTEGER NOT NULL CHECK(rescue IN (0,1)), reason TEXT, commit_sha TEXT, receipt_id TEXT UNIQUE,
            outcome_state TEXT CHECK(outcome_state IN ('queued','passed','failed_exhausted',
                                                        'rescued_passed','rescue_failed')),
            execution_task_id TEXT UNIQUE,
            PRIMARY KEY(task_id,run_key), UNIQUE(task_id,card_id,rescue,attempt)
        )"""
    )
    conn.executemany(
        "INSERT INTO dispatch_pool_cards VALUES (?,?,?,'queued',NULL,0,NULL,NULL)",
        ((task_id, card["cardId"], i) for i, card in enumerate(pool["cards"])),
    )


def _ordered_cards(conn, task_id, approved):
    pool, digest = _definitions(approved)
    stamp = conn.execute("SELECT digest FROM dispatch_pool_approvals WHERE task_id=?", (task_id,)).fetchone()
    if not stamp or stamp[0] != digest:
        raise ValueError("pool_approval_changed")
    definitions = pool["cards"]
    rows = conn.execute(
        "SELECT card_id,ordinal,state,role,attempt,run_key,reason FROM dispatch_pool_cards "
        "WHERE task_id=? ORDER BY ordinal", (task_id,),
    ).fetchall()
    if [(row[0], row[1]) for row in rows] != [(card["cardId"], i) for i, card in enumerate(definitions)]:
        raise ValueError("pool_approval_changed")
    return [
        {**card, "state": row[2], "assignedRole": row[3], "attempt": row[4],
         "runKey": row[5], "reasonCode": row[6]}
        for card, row in zip(definitions, rows, strict=True)
    ]


def allocate(conn, task_id, approved, role, run_key):
    """Assign a queued card to the authenticated idle role in one transaction."""
    _require_transaction(conn)
    if not isinstance(role, str) or role not in POOL_ROLES or not isinstance(run_key, str) or not _RUN.fullmatch(run_key):
        raise ValueError("pool_bad_allocation")
    cards = _ordered_cards(conn, task_id, approved)
    replay = conn.execute("SELECT role,reason,commit_sha FROM dispatch_pool_runs WHERE task_id=? AND run_key=?",
                          (task_id, run_key)).fetchone()
    if replay:
        if replay[0] != role:
            raise ValueError("pool_run_identity_changed")
        return next((card for card in cards if card["runKey"] == run_key and card["state"] in _ACTIVE
                     and replay[1] is None and replay[2] is None), None)
    active = [card for card in cards if card["state"] in _ACTIVE]
    if any(card["assignedRole"] == role for card in active):
        return None
    eligible = [card for card in cards if card["state"] == "queued" and role in card["eligibleRoles"]
                and (card["attempt"] == 0 or card["assignedRole"] == role
                     or card["reasonCode"] == "headless_write_scope_mismatch")]
    # An in-place retry stays with its previous role. Scope violations instead
    # require a clean worktree, so another approved role can take that retry.
    eligible.sort(key=lambda card: (card["attempt"] == 0, card["eligibleRoles"][0] != role))
    rescue = False
    if not eligible and approved["rescueByLead"] and role == "codex" and not active and not any(
            card["state"] == "queued" for card in cards):
        eligible = [card for card in cards if card["state"] == "failed_exhausted"]
        rescue = True
    if not eligible:
        return None
    card = eligible[0]
    if any(paths_overlap(path, other) for path in card["paths"]
           for current in active for other in current["paths"]):
        raise ValueError("pool_write_paths_overlap")
    number = 1 if rescue else card["attempt"] + 1
    if not rescue and number > card["maxAttempts"]:
        raise ValueError("pool_attempt_limit")
    state = "rescuing" if rescue else "executing"
    attempt = card["attempt"] if rescue else number
    changed = conn.execute(
        "UPDATE dispatch_pool_cards SET state=?,role=?,attempt=?,run_key=? "
        "WHERE task_id=? AND card_id=? AND state=?",
        (state, role, attempt, run_key, task_id, card["cardId"], card["state"]),
    ).rowcount
    if changed != 1:
        raise ValueError("pool_card_changed")
    conn.execute("INSERT INTO dispatch_pool_runs VALUES (?,?,?,?,?,?,NULL,NULL,NULL,NULL,NULL)",
                 (task_id, card["cardId"], run_key, role, number, int(rescue)))
    return {**card, "assignedRole": role, "state": state, "attempt": attempt, "runKey": run_key}


def bind_execution(conn, task_id, approved, role, run_key, execution_task_id):
    """Tie the reserved card to one immutable execution identity before granting writes."""
    _require_transaction(conn)
    if (not isinstance(execution_task_id, str) or not _EXECUTION_TASK.fullmatch(execution_task_id)
            or task_id == execution_task_id):
        raise ValueError("pool_bad_execution_identity")
    if not any(card["runKey"] == run_key and card["assignedRole"] == role and card["state"] in _ACTIVE
               for card in _ordered_cards(conn, task_id, approved)):
        raise ValueError("pool_stale_run")
    changed = conn.execute(
        "UPDATE dispatch_pool_runs SET execution_task_id=? WHERE task_id=? AND run_key=? AND role=? "
        "AND outcome_state IS NULL AND (execution_task_id IS NULL OR execution_task_id=?)",
        (execution_task_id, task_id, run_key, role, execution_task_id),
    ).rowcount
    if changed != 1:
        raise ValueError("pool_execution_identity_changed")


def _require_handback(conn, execution_id, approved, role, receipt_id, commit, run_key):
    try:
        row = conn.execute(
            "SELECT a.worktree_json,a.native_delivery_json,v.receipt_id FROM attempts a "
            "JOIN branches b ON b.task_id=a.task_id AND b.role=a.role AND b.current_attempt=a.attempt_no "
            "JOIN receipts h ON h.task_id=a.task_id AND h.role=a.role AND h.attempt_no=a.attempt_no "
            "JOIN receipts v ON v.task_id=a.task_id AND v.role=a.role AND v.attempt_no=a.attempt_no "
            "AND v.handback_id=h.receipt_id WHERE a.task_id=? AND a.role=? AND a.attempt_no='1' "
            "AND a.state='handed_back' AND a.write_state IN ('stopped','closed') "
            "AND b.status='reviewed' AND b.review_state='accepted' AND b.handback_state='final' "
            "AND h.receipt_id=? AND h.source='real' AND h.kind='handback' AND h.state='accepted' "
            "AND v.source='real' AND v.kind='review' AND v.state='accepted'",
            (execution_id, role, receipt_id),
        ).fetchall()
        (worktree, delivery, review), = row
        worktree, delivery = json.loads(worktree), json.loads(delivery)
        if (worktree["commit"] != commit or worktree["base"] != approved.get("baseCommit")
                or not _COMMIT.fullmatch(worktree["base"]) or worktree.get("execution_origin") != "headless_cli"
                or delivery.get("run") != run_key or delivery.get("state") != "finished"
                or not isinstance(review, str) or not review):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("pool_handback_evidence_changed") from None
    return review


def _require_stopped_failure(conn, execution_id, role, run_key, reason):
    rows = conn.execute(
        "SELECT state,write_state,native_delivery_json FROM attempts "
        "WHERE task_id=? AND role=? AND attempt_no='1'", (execution_id, role),
    ).fetchall()
    try:
        (state, write_state, raw), = rows
        reported = json.loads(raw)
        if (state not in ("needs_verification", "stopped") or write_state not in ("stopped", "closed")
                or reported.get("run") != run_key or reported.get("state") not in ("failed", "finished")
                or reported.get("diagnostic", {}).get("reasonCode") != reason):
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ValueError("pool_stop_evidence_required") from None


def record_outcome(conn, task_id, approved, role, run_key, *,
                   verified_sealed, reason=None, commit=None, receipt_id=None):
    """Commit a protected coordinator result after its no-open-writer check."""
    from .headless_coordinator import public_reason

    _require_transaction(conn)
    if verified_sealed is not True:
        raise ValueError("pool_stop_evidence_required")
    success = reason is None
    if success:
        if (not isinstance(commit, str) or not _COMMIT.fullmatch(commit)
                or not isinstance(receipt_id, str) or not re.fullmatch(r"R-[a-f0-9]{16}", receipt_id)):
            raise ValueError("pool_handback_required")
    elif not public_reason(reason) or commit is not None or receipt_id is not None:
        raise ValueError("pool_bad_outcome")
    cards = _ordered_cards(conn, task_id, approved)
    past = conn.execute(
        "SELECT card_id,role,rescue,reason,commit_sha,receipt_id,outcome_state,execution_task_id FROM dispatch_pool_runs "
        "WHERE task_id=? AND run_key=?", (task_id, run_key),
    ).fetchone()
    if not past or past[1] != role:
        raise ValueError("pool_stale_run")
    card = next(card for card in cards if card["cardId"] == past[0])
    rescue = bool(past[2])
    if past[6] is not None:
        if tuple(past[3:6]) != (reason, commit, receipt_id):
            raise ValueError("pool_outcome_changed")
        return past[6]
    if card["runKey"] != run_key or card["assignedRole"] != role or card["state"] != (
            "rescuing" if rescue else "executing"):
        raise ValueError("pool_stale_run")
    if not past[7]:
        raise ValueError("pool_execution_identity_required")
    if success:
        _require_handback(conn, past[7], approved, role, receipt_id, commit, run_key)
        state = "rescued_passed" if rescue else "passed"
    else:
        _require_stopped_failure(conn, past[7], role, run_key, reason)
        retryable = reason in REWORK_CODES or _CLI_EXIT.fullmatch(reason) is not None
        state = ("rescue_failed" if rescue else
                 "queued" if retryable and card["attempt"] < card["maxAttempts"] else "failed_exhausted")
    conn.execute("UPDATE dispatch_pool_runs SET reason=?,commit_sha=?,receipt_id=?,outcome_state=? "
                 "WHERE task_id=? AND run_key=?", (reason, commit, receipt_id, state, task_id, run_key))
    conn.execute("UPDATE dispatch_pool_cards SET state=?,reason=? WHERE task_id=? AND card_id=?",
                 (state, reason, task_id, card["cardId"]))
    return state


def projection(conn, task_id, approved):
    """Return card status without private run keys, paths, or runner output."""
    cards = _ordered_cards(conn, task_id, approved)
    passed = sum(card["state"] in PASS_STATES for card in cards)
    failed = sum(card["state"] in ("failed_exhausted", "rescue_failed") for card in cards)
    awaiting_rescue = approved["rescueByLead"] and any(card["state"] == "failed_exhausted" for card in cards)
    terminal = passed + failed == len(cards) and not awaiting_rescue
    return {
        "cards": [
            {key: card[key] for key in ("cardId", "title", "assignedRole", "state", "attempt", "maxAttempts", "reasonCode")}
            | {"handedBack": card["state"] in PASS_STATES,
               "rescuedByLead": card["state"] in ("rescuing", "rescued_passed", "rescue_failed")}
            for card in cards
        ],
        "passedCount": passed, "failedCount": failed, "totalCards": len(cards),
        "terminal": terminal, "partialSuccess": terminal and 0 < passed < len(cards),
        "canCollect": bool(terminal and passed and (not failed or approved["allowPartialAcceptance"])),
    }


def final_material(conn, task_id, approved):
    """Build canonical batch facts for independent approval, in a pinned ledger read."""
    if not conn.in_transaction:
        raise ValueError("pool_snapshot_transaction_required")
    public = projection(conn, task_id, approved)
    if not public["canCollect"]:
        raise ValueError("pool_not_collectable")
    results = []
    for card in _ordered_cards(conn, task_id, approved):
        item = {"cardId": card["cardId"], "state": card["state"], "role": card["assignedRole"],
                "attempt": card["attempt"], "paths": card["paths"]}
        if card["state"] in PASS_STATES:
            run = conn.execute(
                "SELECT execution_task_id,commit_sha,receipt_id,outcome_state,role,rescue "
                "FROM dispatch_pool_runs WHERE task_id=? AND card_id=? AND run_key=?",
                (task_id, card["cardId"], card["runKey"]),
            ).fetchone()
            rescue = card["state"] == "rescued_passed"
            if (not run or run[3] != card["state"] or run[4] != card["assignedRole"] or run[5] != int(rescue)
                    or not run[0] or not run[1] or not run[2]):
                raise ValueError("pool_handback_evidence_changed")
            review = _require_handback(conn, run[0], approved, run[4], run[2], run[1], card["runKey"])
            item.update(executionTaskId=run[0], runKey=card["runKey"], commit=run[1],
                        handbackId=run[2], reviewId=review)
        else:
            run = conn.execute(
                "SELECT execution_task_id,role,reason,outcome_state FROM dispatch_pool_runs "
                "WHERE task_id=? AND card_id=? AND run_key=?", (task_id, card["cardId"], card["runKey"]),
            ).fetchone()
            if (not run or not run[0] or tuple(run[1:]) !=
                    (card["assignedRole"], card["reasonCode"], card["state"])):
                raise ValueError("pool_stop_evidence_required")
            _require_stopped_failure(conn, run[0], run[1], card["runKey"], run[2])
            item.update(reasonCode=run[2], executionTaskId=run[0], runKey=card["runKey"])
        results.append(item)
    return {"taskId": task_id, "approvalDigest": digest(approved), "baseCommit": approved["baseCommit"],
            "partialSuccess": public["partialSuccess"], "cards": results}
