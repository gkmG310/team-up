"""Fail-closed durable identities for the isolated shared pilot's actions.

Callers authenticate the High desktop and hold the coordinator locks.  An
unknown action is never invoked again; this module does not send to hosts.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time

from .admin_auth import canonical_json

_SCHEMA = ("CREATE TABLE IF NOT EXISTS shared_pilot_steps ("
           "step_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, action TEXT NOT NULL, args_sha256 TEXT NOT NULL, "
           "state TEXT NOT NULL CHECK(state IN ('unknown','committed','rejected')), "
           "result_json TEXT NOT NULL, updated_at REAL NOT NULL)")
_ROLES = ("CREATE TABLE IF NOT EXISTS shared_pilot_dispatch_roles ("
          "task_id TEXT NOT NULL, role TEXT NOT NULL, step_id TEXT NOT NULL, PRIMARY KEY(task_id,role), "
          "FOREIGN KEY(step_id) REFERENCES shared_pilot_steps(step_id))")


def ensure_tables(conn: sqlite3.Connection) -> None:
    for name, ddl in (('shared_pilot_steps', _SCHEMA), ('shared_pilot_dispatch_roles', _ROLES)):
        conn.execute(ddl)
        row = conn.execute("SELECT type,sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
        trigger = conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name=? LIMIT 1", (name,)).fetchone()
        if not row or row[0] != 'table' or row[1] != ddl.replace('IF NOT EXISTS ', '') or trigger:
            raise PermissionError('shared pilot step schema is unverified')


def begin(conn: sqlite3.Connection, *, step_id: str, task_id: str, action: str, args: dict,
          allow_zcode: bool = False) -> dict:
    if not conn.in_transaction or conn.execute('PRAGMA query_only').fetchone()[0]:
        raise ValueError('shared step requires a write transaction')
    if (not isinstance(step_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', step_id)
            or not isinstance(task_id, str) or len(task_id) > 128
            or (not task_id and action != 'issue_binding_challenge')
            or action not in ('confirm_plan', 'dispatch', 'review', 'codex_handback', 'verify_binding', 'verify_delivery', 'register_opencode', 'register_dsh', 'issue_binding_challenge')
            or not isinstance(args, dict)):
        raise ValueError('invalid shared step')
    if action == 'verify_delivery' and (set(args) != {'role'} or args.get('role') not in ('dsh', 'opencode')):
        raise ValueError('invalid verify_delivery role')
    raw = canonical_json({'task_id': task_id, 'action': action, 'args': args})
    if len(raw.encode('utf-8')) > 65536:
        raise ValueError('shared step arguments are too large')
    fingerprint = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    row = conn.execute('SELECT task_id,action,args_sha256,state,result_json FROM shared_pilot_steps WHERE step_id=?',
                       (step_id,)).fetchone()
    if row:
        if row[:3] != (task_id, action, fingerprint):
            raise ValueError('step_args_changed')
        return {'new': False, 'state': row[3], 'result': json.loads(row[4]), 'argsSha256': fingerprint}
    roles = args.get('roles') if action == 'dispatch' else None
    if action == 'dispatch':
        participants = {'codex', 'dsh', 'kimiwork', 'kimicode', 'opencode', 'antigravity'}
        if allow_zcode:
            participants.add('zcode')
        if (not isinstance(roles, list) or not roles
                or any(not isinstance(role, str) or role not in participants for role in roles)
                or len(set(roles)) != len(roles)):
            raise ValueError('invalid dispatch roles')
        if any(conn.execute('SELECT 1 FROM shared_pilot_dispatch_roles WHERE task_id=? AND role=?',
                            (task_id, role)).fetchone() for role in roles):
            raise PermissionError('dispatch_already_reserved')
    conn.execute('INSERT INTO shared_pilot_steps VALUES(?,?,?,?,?,?,?)',
                 (step_id, task_id, action, fingerprint, 'unknown', '{}', time.time()))
    if roles:
        conn.executemany('INSERT INTO shared_pilot_dispatch_roles VALUES(?,?,?)',
                         [(task_id, role, step_id) for role in roles])
    return {'new': True, 'state': 'unknown', 'result': {}, 'argsSha256': fingerprint}


def finish(conn: sqlite3.Connection, *, step_id: str, fingerprint: str, state: str, result: dict) -> None:
    if not conn.in_transaction or conn.execute('PRAGMA query_only').fetchone()[0]:
        raise ValueError('shared step requires a write transaction')
    if state not in ('committed', 'rejected') or not isinstance(result, dict):
        raise ValueError('invalid shared step outcome')
    raw = canonical_json(result)
    if len(raw.encode('utf-8')) > 65536:
        raise ValueError('shared step result is too large')
    cur = conn.execute("UPDATE shared_pilot_steps SET state=?,result_json=?,updated_at=? "
                       "WHERE step_id=? AND args_sha256=? AND state='unknown'",
                       (state, raw, time.time(), step_id, fingerprint))
    if cur.rowcount != 1:
        raise PermissionError('shared step is not pending')


def note_unknown(conn: sqlite3.Connection, *, step_id: str, fingerprint: str, result: dict) -> None:
    if not conn.in_transaction or conn.execute('PRAGMA query_only').fetchone()[0] or not isinstance(result, dict):
        raise ValueError('shared step requires a write transaction and result')
    raw = canonical_json(result)
    if len(raw.encode('utf-8')) > 65536:
        raise ValueError('shared step result is too large')
    cur = conn.execute("UPDATE shared_pilot_steps SET result_json=?,updated_at=? "
                       "WHERE step_id=? AND args_sha256=? AND state='unknown'",
                       (raw, time.time(), step_id, fingerprint))
    if cur.rowcount != 1:
        raise PermissionError('shared step is not pending')
