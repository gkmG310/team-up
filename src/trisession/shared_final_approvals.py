"""Transactional primitives for one human-approved shared final statement.

These functions are not a pipe endpoint. Callers must authenticate the signer
or High approver and hold store.lock -> op_lock -> BEGIN IMMEDIATE. They do not
send, sign, retry, or infer the outcome of a host operation.
"""
from __future__ import annotations

import json
import hashlib
import re
import sqlite3
import time

from .admin_auth import canonical_json
from .shared_final import (
    FINAL_APPROVAL_TTL_SECONDS, build_shared_final_card, shared_final_summary_from_snapshot,
    verify_shared_final_decision,
)


_SCHEMA = ('CREATE TABLE IF NOT EXISTS final_acceptance_approvals ('
                 'request_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, deployment_id TEXT NOT NULL, '
                 'ledger_id TEXT NOT NULL, evidence_sha256 TEXT NOT NULL, summary_json TEXT NOT NULL, '
                 'card_json TEXT NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL, approved_at REAL, expires_at REAL NOT NULL, '
                 'statement_json TEXT NOT NULL DEFAULT \'\', statement_frozen_at REAL, statement_expires_at REAL, '
                 'used INTEGER NOT NULL DEFAULT 0, consumed_nonce TEXT NOT NULL DEFAULT \'\', used_at REAL, '
                 "result_event_seq INTEGER UNIQUE, result_kind TEXT NOT NULL DEFAULT '', "
                 'CHECK(created_at < expires_at), '
                 "CHECK(state NOT IN ('approved','rejected') OR (approved_at IS NOT NULL AND approved_at < expires_at)), "
                 "CHECK(statement_json = '' OR (statement_frozen_at IS NOT NULL AND statement_expires_at IS NOT NULL "
                 'AND statement_frozen_at < expires_at AND statement_frozen_at < statement_expires_at)), '
                 'CHECK(used IN (0,1)), '
                 "CHECK(result_kind IN ('','accepted','drift')), "
                 "CHECK((result_event_seq IS NULL AND result_kind='') OR "
                 "(result_event_seq IS NOT NULL AND result_event_seq > 0 AND result_kind IN ('accepted','drift') AND used=1)), "
                 "CHECK(used = 0 OR (state='approved' AND statement_json<>'' AND statement_expires_at IS NOT NULL "
                 "AND consumed_nonce<>'' AND used_at IS NOT NULL AND used_at < expires_at AND used_at < statement_expires_at)))")


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA)
    row = conn.execute("SELECT type,sql FROM sqlite_master WHERE name='final_acceptance_approvals'").fetchone()
    expected = _SCHEMA.replace('IF NOT EXISTS ', '')
    trigger = conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='final_acceptance_approvals' LIMIT 1").fetchone()
    if not row or row[0] != 'table' or row[1] != expected or trigger:
        raise PermissionError('final approval table schema is unverified')


def _require_write_transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction or conn.execute('PRAGMA query_only').fetchone()[0] != 0:
        raise ValueError('final approval requires an active writable transaction')


def _install_clock(conn, clock) -> None:
    # SQLite invokes this at the UPDATE/INSERT, not at the earlier snapshot.
    conn.create_function('_trisession_final_now', 0, clock)


def _same_live_summary(conn, summary, now):
    live = shared_final_summary_from_snapshot(conn, summary['task_id'], deployment_id=summary['deployment_id'],
                                              ledger_id=summary['ledger_id'], now=summary['expires_at'] - FINAL_APPROVAL_TTL_SECONDS,
                                              _internal_write_transaction=True)
    if live != summary:
        raise PermissionError('final approval snapshot changed')
    return build_shared_final_card(live, now=now)


def pending_cards(conn, *, now: float | None = None, _clock=None) -> list[dict]:
    """Read valid pending cards; a changed snapshot is never shown as current."""
    if not conn.in_transaction:
        raise ValueError('pending cards require a consistent transaction')
    clock = _clock or (time.time if now is None else lambda: now)
    now = clock()
    rows = conn.execute("SELECT request_id,summary_json,card_json,expires_at FROM final_acceptance_approvals "
                        "WHERE state='pending' AND used=0 AND expires_at>? ORDER BY created_at,request_id", (now,)).fetchall()
    cards = []
    for request_id, summary_json, card_json, expires_at in rows:
        summary, card = json.loads(summary_json), json.loads(card_json)
        try:
            if card.get('requestId') != request_id or _same_live_summary(conn, summary, now) != card:
                continue
        except (ValueError, PermissionError):
            continue
        if clock() < expires_at:
            cards.append(card)
    return cards


def decision_status(conn, request_id: str, displayed_digest: str, *, now: float | None = None, _clock=None) -> str:
    """Read a decision for a known card without approving or consuming it."""
    clock = _clock or (time.time if now is None else lambda: now)
    now = clock()
    row = conn.execute('SELECT card_json,state,expires_at,used,task_id,summary_json,result_event_seq,result_kind,consumed_nonce,statement_expires_at '
                       'FROM final_acceptance_approvals WHERE request_id=?',
                       (request_id,)).fetchone()
    if not row:
        raise PermissionError('final approval card is unknown')
    card = json.loads(row[0])
    if card.get('requestId') != request_id or card.get('displayedDigest') != displayed_digest:
        raise PermissionError('final approval card differs')
    if row[3]:
        if row[6] and row[7] == 'accepted':
            event = conn.execute('SELECT type,task_id,payload FROM events WHERE seq=?', (row[6],)).fetchone()
            task = conn.execute('SELECT acceptance_state FROM tasks WHERE task_id=?', (row[4],)).fetchone()
            if event and event[0] == 'task.accepted' and event[1] == row[4] and task and task[0] == 'accepted':
                try:
                    stamp = json.loads(event[2])['tasks']['_final_approval']
                    if stamp == {'request_id': request_id, 'nonce_sha256': hashlib.sha256(row[8].encode()).hexdigest()}:
                        return 'committed'
                except (ValueError, KeyError, TypeError, AttributeError):
                    pass
        # A consumed approval could have recorded artifact drift, not acceptance.
        return 'needs_verification'
    effective_expiry = min(row[2], row[9]) if row[1] == 'approved' and row[9] is not None else row[2]
    if effective_expiry <= now and row[1] in ('pending', 'approved'):
        return 'expired'
    if row[1] in ('pending', 'approved'):
        if not conn.in_transaction:
            raise ValueError('final approval status requires a consistent transaction')
        try:
            if _same_live_summary(conn, json.loads(row[5]), now) != card:
                return 'stale'
        except (ValueError, PermissionError):
            return 'stale'
        if clock() >= effective_expiry:
            return 'expired'
    return row[1]


def _latest(conn, task_id):
    return conn.execute(
        "SELECT request_id,state,expires_at,statement_expires_at,used,card_json,created_at "
        "FROM final_acceptance_approvals WHERE task_id=? ORDER BY created_at DESC, request_id DESC LIMIT 1",
        (task_id,),
    ).fetchone()


def _expired(row, now):
    return (row[1] in ("pending", "approved") and row[2] <= now
            or row[1] == "approved" and row[3] is not None and row[3] <= now)


def _reapplyable(row, now):
    return bool(row and not row[4] and (row[1] in ("rejected", "expired") or _expired(row, now)))


def _stale_for_reapply(conn, row):
    if row[1] not in ("pending", "approved"):
        return False
    changed = conn.execute(
        "UPDATE final_acceptance_approvals SET state='stale' WHERE request_id=? AND used=0 AND state=?",
        (row[0], row[1]),
    )
    if changed.rowcount != 1:
        raise PermissionError("final approval changed before renewal")
    return True


def final_approval_projection(conn, task_id, *, deploy, can_collect, now=None):
    now = time.time() if now is None else now
    row = _latest(conn, task_id)
    if not row:
        return None
    request_id, _, expires, statement_expiry, used, raw_card, _ = row
    card = json.loads(raw_card)
    if (card.get("deploymentId") != deploy.get("deployment_id")
            or card.get("ledgerId") != deploy.get("ledger_instance_id")
            or card.get("taskId") != task_id):
        return None
    state = ("expired" if not used and _expired(row, now)
             else decision_status(conn, request_id, card["displayedDigest"], now=now))
    return {"requestId": request_id, "state": "stale" if state == "needs_verification" else state,
            "expiresAt": min(expires, statement_expiry) if statement_expiry is not None else expires,
            "canReapply": bool(can_collect and _reapplyable(row, now))}


def record_replaced_final(conn, row, replacement, *, task_id, desktop_session, draft, now):
    from .approval_history import record_history_in_tx

    record_history_in_tx(
        conn, kind="accept", request_id=row[0], title=f"终验放行 {task_id}", outcome="stale",
        summary="原终验单已由重新发起的待审单替换", desktop_session=desktop_session,
        project_id=draft.get("projectId", "proj-default"),
        roles=[{"name": draft.get("leadRole") or "codex", "is_lead": True}],
        meta={"task_id": task_id, "previous_state": row[1], "replacement_request_id": replacement},
        created_at=row[6], decided_at=now,
    )


def prepare_desktop_reapply(service, deployment, request, desktop_session):
    """Prepare a replacement card, leaving decisions and signatures to their existing principals."""
    from .pool_runtime import linked_run
    from .shared_task_start import approved_card
    from .snapshot import _public_ref
    from .task_stop_closeout import TERMINAL_TASK_STATES

    ref = request.get("task_ref")
    if (set(request) != {"op", "task_ref"} or not service._production_mode
            or not isinstance(ref, str) or not re.fullmatch(r"TASK-[0-9A-F]{8}", ref)):
        return {"ok": False, "code": "bad_final_reapply"}
    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        matches = [row for row in conn.execute(
            "SELECT t.task_id,t.status,t.acceptance_state,t.cancel_state FROM tasks t "
            "JOIN shared_task_drafts d ON d.task_id=t.task_id "
            "WHERE t.source='real' AND d.state='committed' AND d.desktop_session=?", (desktop_session,),
        ) if _public_ref("TASK", row[0]) == ref]
        if len(matches) != 1:
            return {"ok": False, "code": "final_task_not_found"}
        task_id, status, acceptance, cancellation = matches[0]
        if status == "accepted" or acceptance == "accepted":
            return {"ok": False, "code": "task_already_accepted"}
        if (status in (*TERMINAL_TASK_STATES, "paused") or cancellation not in (None, "", "none")
                or linked_run(conn, task_id)):
            return {"ok": False, "code": "final_approval_not_ready"}
        approved = approved_card(conn, task_id)
        if (not approved or approved.get("deploymentId") != deployment["deployment_id"]
                or approved.get("ledgerId") != deployment["ledger_instance_id"]):
            return {"ok": False, "code": "final_approval_not_ready"}
        ensure_table(conn)
        now = time.time()
        row = _latest(conn, task_id)
        if not row or row[4]:
            return {"ok": False, "code": "final_approval_not_ready"}
        result = {"ok": True, "taskRef": ref, "state": "pending_human_approval"}
        if row[1] in ("pending", "approved") and not _expired(row, now):
            card = json.loads(row[5])
            if decision_status(conn, row[0], card["displayedDigest"], now=now) not in ("pending", "approved"):
                return {"ok": False, "code": "final_approval_not_ready"}
            return dict(result, requestId=row[0], reapplied=False,
                        state="approved" if row[1] == "approved" else result["state"])
        if not _reapplyable(row, now):
            return {"ok": False, "code": "final_approval_not_ready"}
        try:
            summary = shared_final_summary_from_snapshot(
                conn, task_id, deployment_id=deployment["deployment_id"], ledger_id=deployment["ledger_instance_id"],
                now=now, _internal_write_transaction=True,
            )
            superseded = _stale_for_reapply(conn, row)
            card = prepare(conn, summary)
        except (ValueError, PermissionError):
            conn.rollback()
            return {"ok": False, "code": "final_approval_not_ready"}
        if superseded:
            record_replaced_final(conn, row, card["requestId"], task_id=task_id, desktop_session=desktop_session,
                                  draft=approved["draft"], now=now)
        conn.commit()
        return dict(result, requestId=card["requestId"], reapplied=True)


def prepare(conn, summary: dict, *, now: float | None = None, _clock=None) -> dict:
    _require_write_transaction(conn)
    clock = _clock or (time.time if now is None else lambda: now)
    _install_clock(conn, clock)
    now = clock()
    card = _same_live_summary(conn, summary, now)
    existing = conn.execute(
        "SELECT request_id,card_json,summary_json FROM final_acceptance_approvals WHERE task_id=? AND state IN ('pending','approved') "
        "AND used=0 AND expires_at>?", (summary['task_id'], now),
    ).fetchall()
    if existing:
        if len(existing) != 1:
            raise PermissionError('multiple final approvals are active')
        if existing[0][0] == card['requestId'] and json.loads(existing[0][1]) == card:
            return card
        old_still_current = False
        try:
            old_summary, old_card = json.loads(existing[0][2]), json.loads(existing[0][1])
            old_still_current = _same_live_summary(conn, old_summary, now) == old_card
        except (ValueError, KeyError, TypeError, PermissionError):
            pass
        if old_still_current:
            raise PermissionError('another final approval is already active')
        cur = conn.execute("UPDATE final_acceptance_approvals SET state='stale' "
                           "WHERE request_id=? AND state IN ('pending','approved') AND used=0", (existing[0][0],))
        if cur.rowcount != 1:
            raise PermissionError('final approval changed while marking stale')
    if clock() >= summary['expires_at']:
        raise PermissionError('final approval expired before preparation')
    try:
        cur = conn.execute(
            'INSERT INTO final_acceptance_approvals(request_id,task_id,deployment_id,ledger_id,evidence_sha256,'
            'summary_json,card_json,state,created_at,expires_at) '
            'SELECT ?,?,?,?,?,?,?,?,_trisession_final_now(),? WHERE ?>_trisession_final_now()',
            (card['requestId'], summary['task_id'], summary['deployment_id'], summary['ledger_id'],
             summary['evidence_sha256'], canonical_json(summary), canonical_json(card), 'pending', summary['expires_at'],
             summary['expires_at']),
        )
    except sqlite3.IntegrityError as exc:
        raise PermissionError('final approval preparation was not committed') from exc
    if cur.rowcount != 1:
        raise PermissionError('final approval expired before preparation')
    return card


def decide(conn, request_id: str, displayed_digest: str, decision: str, *, now: float | None = None, _clock=None) -> str:
    _require_write_transaction(conn)
    clock = _clock or (time.time if now is None else lambda: now)
    _install_clock(conn, clock)
    now = clock()
    if decision not in ('approve', 'reject'):
        raise ValueError('invalid final approval decision')
    row = conn.execute('SELECT summary_json,card_json,state,expires_at,used FROM final_acceptance_approvals WHERE request_id=?',
                       (request_id,)).fetchone()
    if not row or row[2] != 'pending' or row[4] or now >= row[3]:
        raise PermissionError('final approval is not pending')
    summary, card = json.loads(row[0]), json.loads(row[1])
    if card.get('displayedDigest') != displayed_digest or _same_live_summary(conn, summary, now) != card:
        raise PermissionError('final approval card changed')
    now = clock()
    if now >= row[3]:
        raise PermissionError('final approval expired before decision')
    state = 'approved' if decision == 'approve' else 'rejected'
    try:
        cur = conn.execute("UPDATE final_acceptance_approvals SET state=?,approved_at=_trisession_final_now() "
                           "WHERE request_id=? AND state='pending' AND used=0 AND expires_at>_trisession_final_now()",
                           (state, request_id))
    except sqlite3.IntegrityError as exc:
        raise PermissionError('final approval decision was not committed') from exc
    if cur.rowcount != 1:
        raise PermissionError('final approval decision was already applied')
    from .approval_history import record_history_in_tx

    task_id = str(summary.get('task_id') or '')
    proj = ''
    sess = 0
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_task_drafts'").fetchone():
        dr = conn.execute(
            "SELECT json_extract(card_json,'$.draft.projectId'), desktop_session FROM shared_task_drafts WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if dr:
            proj = str(dr[0] or 'proj-default')
            sess = int(dr[1] or 0)
    record_history_in_tx(
        conn,
        kind='accept',
        request_id=request_id,
        title=f"终验放行 {task_id}",
        summary='独立签名校验与交付终验确认',
        outcome=state,
        project_id=proj,
        desktop_session=sess,
        roles=[{'name': str(summary.get('leadRole') or summary.get('lead_role') or 'codex'), 'is_lead': True}],
        meta={'request_id': request_id, 'task_id': task_id, 'digest': str(displayed_digest or '')[:24]},
        created_at=float(now),
        decided_at=float(now),
    )
    return state


def freeze_statement(conn, request_id: str, statement: dict, *, now: float | None = None, _clock=None) -> dict:
    _require_write_transaction(conn)
    clock = _clock or (time.time if now is None else lambda: now)
    _install_clock(conn, clock)
    now = clock()
    row = conn.execute('SELECT summary_json,card_json,state,approved_at,expires_at,used,statement_json '
                       'FROM final_acceptance_approvals WHERE request_id=?', (request_id,)).fetchone()
    if not row or row[2] != 'approved' or row[5] or now >= row[4]:
        raise PermissionError('final approval decision required')
    summary, card = json.loads(row[0]), json.loads(row[1])
    if _same_live_summary(conn, summary, now) != card:
        raise PermissionError('final approval snapshot changed')
    saved = json.loads(row[6]) if row[6] else statement
    now = clock()
    if now >= row[4]:
        raise PermissionError('final approval expired before statement')
    verify_shared_final_decision({'state': 'approved', 'decisionAt': row[3], 'summary': summary, 'card': card},
                                 saved, now=now)
    if not row[6]:
        try:
            cur = conn.execute("UPDATE final_acceptance_approvals SET statement_json=?,statement_frozen_at=_trisession_final_now(), "
                               "statement_expires_at=? "
                               "WHERE request_id=? AND state='approved' AND used=0 AND statement_json='' "
                               "AND expires_at>_trisession_final_now() AND ?>_trisession_final_now()",
                               (canonical_json(saved), saved['expires_at'], request_id, saved['expires_at']))
        except sqlite3.IntegrityError as exc:
            raise PermissionError('final statement was not committed') from exc
        if cur.rowcount != 1:
            raise PermissionError('final statement could not be frozen')
    return saved


def consume(conn, request_id: str, statement: dict, *, now: float | None = None, _clock=None) -> None:
    _require_write_transaction(conn)
    clock = _clock or (time.time if now is None else lambda: now)
    _install_clock(conn, clock)
    now = clock()
    row = conn.execute('SELECT summary_json,card_json,state,approved_at,expires_at,used,statement_json '
                       'FROM final_acceptance_approvals WHERE request_id=?', (request_id,)).fetchone()
    if not row or row[2] != 'approved' or row[5] or now >= row[4] or not row[6]:
        raise PermissionError('final approval decision required')
    summary, card = json.loads(row[0]), json.loads(row[1])
    if _same_live_summary(conn, summary, now) != card or json.loads(row[6]) != statement:
        raise PermissionError('final approval no longer matches the statement')
    now = clock()
    if now >= row[4]:
        raise PermissionError('final approval expired before consumption')
    verify_shared_final_decision({'state': 'approved', 'decisionAt': row[3], 'summary': summary, 'card': card},
                                 statement, now=now)
    try:
        cur = conn.execute("UPDATE final_acceptance_approvals SET used=1,consumed_nonce=?,used_at=_trisession_final_now() "
                           "WHERE request_id=? AND state='approved' AND used=0 "
                           "AND expires_at>_trisession_final_now() AND ?>_trisession_final_now()",
                           (statement['nonce'], request_id, statement['expires_at']))
    except sqlite3.IntegrityError as exc:
        raise PermissionError('final approval consumption was not committed') from exc
    if cur.rowcount != 1:
        raise PermissionError('final approval was already consumed')
    from .approval_history import record_history_in_tx

    task_id = str(summary.get('task_id') or '')
    proj = ''
    sess = 0
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_task_drafts'").fetchone():
        dr = conn.execute(
            "SELECT json_extract(card_json,'$.draft.projectId'), desktop_session FROM shared_task_drafts WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if dr:
            proj = str(dr[0] or 'proj-default')
            sess = int(dr[1] or 0)
    record_history_in_tx(
        conn,
        kind='accept',
        request_id=request_id,
        title=f"终验放行 {task_id}",
        summary='独立签名校验与交付终验确认',
        outcome='used',
        project_id=proj,
        desktop_session=sess,
        roles=[{'name': str(summary.get('leadRole') or summary.get('lead_role') or 'codex'), 'is_lead': True}],
        meta={'request_id': request_id, 'task_id': task_id},
        decided_at=float(now),
    )


def verify_candidate(conn, statement: dict, *, now: float | None = None, _clock=None) -> str:
    """Read-check the unique frozen approval before any acceptance side effect."""
    clock = _clock or (time.time if now is None else lambda: now)
    now = clock()
    rows = conn.execute('SELECT request_id,summary_json,card_json,state,approved_at,expires_at,used,statement_json '
                        'FROM final_acceptance_approvals WHERE statement_json=?',
                        (canonical_json(statement),)).fetchall()
    if len(rows) != 1:
        raise PermissionError('final approval decision required')
    request_id, summary_json, card_json, state, approved_at, expires_at, used, statement_json = rows[0]
    if state != 'approved' or used or now >= expires_at:
        raise PermissionError('final approval decision required')
    summary, card = json.loads(summary_json), json.loads(card_json)
    if _same_live_summary(conn, summary, now) != card:
        raise PermissionError('final approval snapshot changed')
    now = clock()
    if now >= expires_at:
        raise PermissionError('final approval expired before verification')
    verify_shared_final_decision({'state': 'approved', 'decisionAt': approved_at, 'summary': summary, 'card': card},
                                 statement, now=now)
    return request_id


def link_result(conn, request_id: str, event_seq: int, *, task_id: str, kind: str) -> None:
    """Bind an already-consumed approval to its exact event in the same transaction."""
    _require_write_transaction(conn)
    types = {'accepted': 'task.accepted', 'drift': 'task.artifact_drift'}
    if kind not in types or type(event_seq) is not int or event_seq <= 0:
        raise ValueError('invalid final approval outcome')
    event = conn.execute('SELECT type,task_id,payload FROM events WHERE seq=?', (event_seq,)).fetchone()
    row = conn.execute('SELECT consumed_nonce FROM final_acceptance_approvals '
                       'WHERE request_id=? AND task_id=? AND used=1', (request_id, task_id)).fetchone()
    if not event or event[0] != types[kind] or event[1] != task_id or not row or not row[0]:
        raise PermissionError('final approval outcome event does not match')
    try:
        stamp = json.loads(event[2])['tasks']['_final_approval']
    except (ValueError, KeyError, TypeError):
        raise PermissionError('final approval outcome proof is missing') from None
    if stamp != {'request_id': request_id, 'nonce_sha256': hashlib.sha256(row[0].encode()).hexdigest()}:
        raise PermissionError('final approval outcome proof differs')
    if kind == 'accepted':
        task = conn.execute('SELECT acceptance_state FROM tasks WHERE task_id=?', (task_id,)).fetchone()
        if not task or task[0] != 'accepted':
            raise PermissionError('accepted outcome has no accepted task')
    cur = conn.execute("UPDATE final_acceptance_approvals SET result_event_seq=?,result_kind=? "
                       "WHERE request_id=? AND task_id=? AND state='approved' AND used=1 "
                       "AND result_event_seq IS NULL AND result_kind=''",
                       (event_seq, kind, request_id, task_id))
    if cur.rowcount != 1:
        raise PermissionError('final approval outcome is already linked or unavailable')
