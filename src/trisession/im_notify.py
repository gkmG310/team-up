"""Public, read-only notifications for the local desktop."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import re
import sqlite3
import time


_TASK_REF = re.compile(r"TASK-[A-F0-9]{8}")
_COPY = {
    "pending_approval": ("待人工确认", "请在本机 Team up 人工确认窗查看。"),
    "blocked": ("任务待核", "请在本机 Team up 查看状态。"),
    "completed": ("任务已验收", "请在本机 Team up 查看结果。"),
}


def approval_waiting(conn: sqlite3.Connection, desktop_session: int, queue) -> bool:
    """Read the active desktop's pending state under the coordinator's existing locks."""
    from .approval import LIVENESS_SECONDS
    from .shared_final_approvals import pending_cards

    if type(desktop_session) is not int or desktop_session < 1 or not conn.in_transaction:
        return False
    now = time.time()
    if queue is not None:
        for intent in queue.intents.values():
            if (intent.state != "pending" or intent.deadline <= now
                    or getattr(intent.server._caller_token, "session_id", None) != desktop_session):
                continue
            manual = (intent.server.endpoint.get("hostType") in ("kimiwork", "kimicode")
                      or getattr(intent.server, "_protected_manual", False))
            if manual or now - intent.last_seen <= LIVENESS_SECONDS:
                return True

    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('shared_task_drafts','shared_session_rebinds','final_acceptance_approvals')")}
        for table in ("shared_task_drafts", "shared_session_rebinds"):
            if table in tables and conn.execute(
                    f"SELECT 1 FROM {table} WHERE desktop_session=? AND state='pending' "
                    "AND expires_at>? LIMIT 1", (desktop_session, now)).fetchone():
                return True
        return "final_acceptance_approvals" in tables and bool(pending_cards(conn, now=now))
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return False


def _card(kind: str, task_ref: str) -> dict[str, str]:
    title, body = _COPY[kind]
    return {"kind": kind, "title": title, "body": body, "taskRef": task_ref}


def notification_cards(snapshot: Mapping, *, awaiting_approval: bool = False) -> list[dict[str, str]]:
    """Return at most one card. Approval must be observed separately by the caller."""
    task = snapshot.get("task")
    if not isinstance(task, dict):
        task = {}
    raw_ref = task.get("id")
    task_ref = raw_ref if isinstance(raw_ref, str) and _TASK_REF.fullmatch(raw_ref) else ""
    if awaiting_approval is True:
        return [_card("pending_approval", "")]
    if not task_ref:
        return []

    agents = snapshot.get("agents")
    if isinstance(agents, list):
        for agent in agents[:6]:
            activity = agent.get("activity") if isinstance(agent, dict) else None
            if isinstance(activity, dict) and activity.get("state") in ("blocked", "needs-verification"):
                return [_card("blocked", task_ref)]
    history = task.get("historyVerification")
    if isinstance(history, dict) and history.get("historicalAccepted") is True:
        return [_card("completed", task_ref)]
    stage = task.get("stage")
    if isinstance(stage, dict) and stage.get("label") in ("阻塞待处理", "已暂停派工"):
        return [_card("blocked", task_ref)]
    return []


def deliver_notification(card: object, sink: Callable[[dict[str, str]], object]) -> bool:
    """Call a trusted desktop sink after commit. Drop malformed cards and isolate sink failures."""
    if not isinstance(card, dict):
        return False
    kind, task_ref = card.get("kind"), card.get("taskRef")
    if (not isinstance(kind, str) or kind not in _COPY or not isinstance(task_ref, str)
            or (not _TASK_REF.fullmatch(task_ref) and not (kind == "pending_approval" and task_ref == ""))):
        return False
    safe = _card(kind, task_ref)
    if card != safe:
        return False
    try:
        return sink(safe) is not False
    except Exception:
        return False
