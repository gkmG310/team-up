from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import re
import sqlite3
import uuid

DEFAULT_PROJECT_ID = "proj-default"
DEFAULT_PROJECT_NAME = "默认项目"

MAX_NAME = 120
MAX_PATH = 1024
MAX_ROLE = 64
MAX_KIND = 64
MAX_TITLE = 200
MAX_BODY = 8000
MAX_LIMIT = 500

_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WIN_RESERVED_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_WIN_FORBIDDEN_CHARS = set('<>:"/\\|?*')


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@contextmanager
def _write_tx(conn: sqlite3.Connection):
    if conn.in_transaction:
        sp = f"sp_ps_{uuid.uuid4().hex[:12]}"
        conn.execute(f"SAVEPOINT {sp}")
        try:
            yield
            conn.execute(f"RELEASE SAVEPOINT {sp}")
        except BaseException:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            except Exception:
                pass
            try:
                conn.execute(f"RELEASE SAVEPOINT {sp}")
            except Exception:
                pass
            raise
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise


def _non_empty_text(value: object, field: str, max_len: int, *, allow_newlines: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field}_must_be_str")
    if "\x00" in value:
        raise ValueError(f"{field}_contains_nul")
    if not allow_newlines and any(ord(ch) < 32 for ch in value):
        raise ValueError(f"{field}_contains_control_chars")
    if allow_newlines and any(ord(ch) < 32 and ch not in "\r\n\t" for ch in value):
        raise ValueError(f"{field}_contains_control_chars")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field}_empty")
    if len(cleaned) > max_len:
        raise ValueError(f"{field}_too_long")
    return cleaned


def _optional_text(value: object, field: str, max_len: int, *, allow_newlines: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field}_must_be_str")
    if "\x00" in value:
        raise ValueError(f"{field}_contains_nul")
    if not allow_newlines and any(ord(ch) < 32 for ch in value):
        raise ValueError(f"{field}_contains_control_chars")
    if allow_newlines and any(ord(ch) < 32 and ch not in "\r\n\t" for ch in value):
        raise ValueError(f"{field}_contains_control_chars")
    if len(value) > max_len:
        raise ValueError(f"{field}_too_long")
    return value


def _validate_project_id(project_id: str | None) -> str:
    if project_id is None:
        return f"proj-{uuid.uuid4().hex[:12]}"
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.match(project_id):
        raise ValueError("invalid_project_id")
    return project_id


def _validate_task_id(task_id: object) -> str:
    if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id):
        raise ValueError("invalid_task_id")
    return task_id


def _workspace_path(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("workspace_path_must_be_str")
    if value != value.strip() or not value:
        raise ValueError("workspace_path_invalid_whitespace_or_empty")
    if len(value) > MAX_PATH:
        raise ValueError("workspace_path_too_long")
    if "\x00" in value or any(ord(ch) < 32 for ch in value):
        raise ValueError("workspace_path_contains_control_chars")
    if value.startswith("\\\\") or value.startswith("//"):
        raise ValueError("workspace_path_unc_or_device_forbidden")

    if _WIN_DRIVE_RE.match(value):
        if len(value) < 3 or value[2] not in ("\\", "/"):
            raise ValueError("workspace_path_drive_relative_forbidden")
        rest = value[3:]
    elif value.startswith("/"):
        rest = value[1:]
    else:
        raise ValueError("workspace_path_must_be_absolute")

    segments = [seg for seg in re.split(r"[\\/]", rest) if seg != ""]
    for seg in segments:
        if seg in (".", ".."):
            raise ValueError("workspace_path_traversal_forbidden")
        if seg != seg.strip() or seg.endswith("."):
            raise ValueError("workspace_path_invalid_segment_affix")
        if any(ch in _WIN_FORBIDDEN_CHARS for ch in seg):
            raise ValueError("workspace_path_invalid_chars")
        stem = seg.split(".", 1)[0].upper()
        if stem in _WIN_RESERVED_STEMS:
            raise ValueError("workspace_path_reserved_device_name")
    return value


def _row_to_project(row: sqlite3.Row | tuple) -> dict:
    return {
        "project_id": row[0],
        "name": row[1],
        "workspace_path": row[2],
        "repo_branch": row[3],
        "archived": bool(row[4]),
        "created_at": row[5],
    }


def _row_to_message(row: sqlite3.Row | tuple) -> dict:
    return {
        "id": int(row[0]),
        "project_id": row[1],
        "task_id": row[2],
        "sender_role": row[3],
        "msg_kind": row[4],
        "title": row[5],
        "body": row[6],
        "meta": json.loads(row[7] or "{}"),
        "created_at": row[8],
    }


def _tasks_table_has_task_id(conn: sqlite3.Connection) -> bool:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
    ).fetchone()
    if exists is None:
        return False
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    return "task_id" in cols


def migrate_unassigned_tasks(conn: sqlite3.Connection) -> int:
    now = _utc_now()
    migrated = 0
    with _write_tx(conn):
        unassigned_ids: list[str] = []
        seen: set[str] = set()
        if _tasks_table_has_task_id(conn):
            rows = conn.execute(
                """
                SELECT DISTINCT t.task_id
                FROM tasks t
                LEFT JOIN task_projects tp ON tp.task_id = t.task_id
                WHERE t.task_id IS NOT NULL AND trim(t.task_id) != '' AND tp.task_id IS NULL
                """
            ).fetchall()
            for (tid,) in rows:
                if tid not in seen:
                    seen.add(tid)
                    unassigned_ids.append(tid)
        rows2 = conn.execute(
            """
            SELECT DISTINCT m.task_id
            FROM task_messages m
            LEFT JOIN task_projects tp ON tp.task_id = m.task_id
            WHERE m.task_id IS NOT NULL AND trim(m.task_id) != '' AND tp.task_id IS NULL
            """
        ).fetchall()
        for (tid,) in rows2:
            if tid not in seen:
                seen.add(tid)
                unassigned_ids.append(tid)

        for tid in unassigned_ids:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO task_projects (task_id, project_id, assigned_at)
                VALUES (?, ?, ?)
                """,
                (tid, DEFAULT_PROJECT_ID, now),
            )
            if cur.rowcount and cur.rowcount > 0:
                migrated += int(cur.rowcount)
                conn.execute(
                    "UPDATE task_messages SET project_id = ? WHERE task_id = ?",
                    (DEFAULT_PROJECT_ID, tid),
                )
    return migrated


def ensure_schema(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise RuntimeError("ensure_schema_cannot_run_inside_transaction")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    with _write_tx(conn):
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS projects (
                project_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                workspace_path TEXT NOT NULL,
                repo_branch TEXT NOT NULL DEFAULT '',
                archived INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS task_projects (
                task_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                assigned_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS task_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL REFERENCES projects(project_id),
                task_id TEXT NOT NULL,
                sender_role TEXT NOT NULL,
                msg_kind TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS workbench_task_state (
                task_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0,
                deleted INTEGER NOT NULL DEFAULT 0,
                title TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                display_title TEXT NOT NULL DEFAULT ''
            )
            """
        )
        if "display_title" not in {row[1] for row in conn.execute("PRAGMA table_info(workbench_task_state)")}:
            conn.execute("ALTER TABLE workbench_task_state ADD COLUMN display_title TEXT NOT NULL DEFAULT ''")
        state_columns = {row[1] for row in conn.execute("PRAGMA table_info(workbench_task_state)")}
        for column in ("request_id", "start_state", "dispatch_json", "origin_deployment", "snapshot_json"):
            if column not in state_columns:
                conn.execute(f"ALTER TABLE workbench_task_state ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS workbench_start_request "
            "ON workbench_task_state(request_id) WHERE request_id != ''"
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_task_messages_proj_id
            ON task_messages(project_id, id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_task_messages_proj_task_id
            ON task_messages(project_id, task_id, id)
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO projects (
                project_id, name, workspace_path, repo_branch, archived, created_at
            ) VALUES (?, ?, '', '', 0, ?)
            """,
            (DEFAULT_PROJECT_ID, DEFAULT_PROJECT_NAME, _utc_now()),
        )
        migrate_unassigned_tasks(conn)


def get_project(conn: sqlite3.Connection, project_id: str) -> dict | None:
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.match(project_id):
        return None
    row = conn.execute(
        """
        SELECT project_id, name, workspace_path, repo_branch, archived, created_at
        FROM projects
        WHERE project_id = ?
        """,
        (project_id,),
    ).fetchone()
    return _row_to_project(row) if row is not None else None


def list_projects(conn: sqlite3.Connection, *, include_archived: bool = False) -> list[dict]:
    if include_archived:
        rows = conn.execute(
            """
            SELECT project_id, name, workspace_path, repo_branch, archived, created_at
            FROM projects
            ORDER BY created_at ASC, project_id ASC
            """
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT project_id, name, workspace_path, repo_branch, archived, created_at
            FROM projects
            WHERE archived = 0
            ORDER BY created_at ASC, project_id ASC
            """
        ).fetchall()
    return [_row_to_project(row) for row in rows]


def project_readonly_mounts(conn, project_id: str) -> list[dict]:
    from .dispatch_spec import normalize_readonly_mounts

    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='project_readonly_mounts' AND type='table'").fetchone():
        return []
    row = conn.execute("SELECT mounts FROM project_readonly_mounts WHERE project_id=?", (project_id,)).fetchone()
    return normalize_readonly_mounts(json.loads(row[0])) if row else []


def set_project_readonly_mounts(conn, project_id: str, mounts) -> list[dict]:
    from .dispatch_spec import normalize_readonly_mounts

    mounts = normalize_readonly_mounts(mounts)
    with _write_tx(conn):
        project = get_project(conn, project_id)
        if not project or project_id == DEFAULT_PROJECT_ID or project["archived"]:
            raise ValueError("readonly_mount_project_unavailable")
        conn.execute("CREATE TABLE IF NOT EXISTS project_readonly_mounts "
                     "(project_id TEXT PRIMARY KEY REFERENCES projects(project_id), mounts TEXT NOT NULL)")
        conn.execute("INSERT INTO project_readonly_mounts VALUES (?,?) ON CONFLICT(project_id) DO UPDATE SET mounts=excluded.mounts",
                     (project_id, json.dumps(mounts, separators=(",", ":"))))
    return mounts


def create_project(
    conn: sqlite3.Connection,
    name: str,
    workspace_path: str,
    *,
    project_id: str | None = None,
    repo_branch: str = "",
) -> dict:
    clean_name = _non_empty_text(name, "name", MAX_NAME)
    clean_path = _workspace_path(workspace_path)
    clean_pid = _validate_project_id(project_id)
    clean_branch = _optional_text(repo_branch, "repo_branch", MAX_NAME).strip()
    now = _utc_now()

    with _write_tx(conn):
        existing = conn.execute(
            """
            SELECT project_id, name, workspace_path, repo_branch, archived, created_at
            FROM projects
            WHERE project_id = ?
            """,
            (clean_pid,),
        ).fetchone()
        if existing is not None:
            existing_dict = _row_to_project(existing)
            if (
                existing_dict["name"] == clean_name
                and existing_dict["workspace_path"] == clean_path
                and existing_dict["repo_branch"] == clean_branch
            ):
                return existing_dict
            raise ValueError("project_id_conflict")

        conn.execute(
            """
            INSERT INTO projects (
                project_id, name, workspace_path, repo_branch, archived, created_at
            ) VALUES (?, ?, ?, ?, 0, ?)
            """,
            (clean_pid, clean_name, clean_path, clean_branch, now),
        )
        row = conn.execute(
            """
            SELECT project_id, name, workspace_path, repo_branch, archived, created_at
            FROM projects
            WHERE project_id = ?
            """,
            (clean_pid,),
        ).fetchone()
    assert row is not None
    return _row_to_project(row)


def rename_project(conn: sqlite3.Connection, project_id: str, name: str) -> dict:
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.match(project_id):
        raise ValueError("invalid_project_id")
    clean_name = _non_empty_text(name, "name", MAX_NAME)
    with _write_tx(conn):
        existing = conn.execute(
            "SELECT archived FROM projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if existing is None or bool(existing[0]):
            raise ValueError("unknown_project")
        conn.execute(
            "UPDATE projects SET name = ? WHERE project_id = ?",
            (clean_name, project_id),
        )
        row = conn.execute(
            """
            SELECT project_id, name, workspace_path, repo_branch, archived, created_at
            FROM projects
            WHERE project_id = ?
            """,
            (project_id,),
        ).fetchone()
    assert row is not None
    return _row_to_project(row)


def archive_project(conn: sqlite3.Connection, project_id: str) -> dict:
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.match(project_id):
        raise ValueError("invalid_project_id")
    with _write_tx(conn):
        existing = conn.execute(
            "SELECT 1 FROM projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if existing is None:
            raise ValueError("unknown_project")
        conn.execute(
            "UPDATE projects SET archived = 1 WHERE project_id = ?",
            (project_id,),
        )
        row = conn.execute(
            """
            SELECT project_id, name, workspace_path, repo_branch, archived, created_at
            FROM projects
            WHERE project_id = ?
            """,
            (project_id,),
        ).fetchone()
    assert row is not None
    return _row_to_project(row)


def assign_task_project(conn: sqlite3.Connection, task_id: str, project_id: str) -> dict:
    clean_task_id = _validate_task_id(task_id)
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.match(project_id):
        raise ValueError("invalid_project_id")
    now = _utc_now()

    with _write_tx(conn):
        proj_exists = conn.execute(
            "SELECT 1 FROM projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if proj_exists is None:
            raise ValueError("unknown_project")

        current = conn.execute(
            "SELECT project_id, assigned_at FROM task_projects WHERE task_id = ?",
            (clean_task_id,),
        ).fetchone()
        if current is not None:
            if current[0] == project_id:
                return {
                    "task_id": clean_task_id,
                    "project_id": current[0],
                    "assigned_at": current[1],
                }
            has_history = conn.execute(
                "SELECT 1 FROM task_messages WHERE task_id = ? LIMIT 1",
                (clean_task_id,),
            ).fetchone()
            if has_history is not None:
                raise ValueError("task_has_history_cannot_rebind")
            conn.execute(
                """
                UPDATE task_projects
                SET project_id = ?, assigned_at = ?
                WHERE task_id = ?
                """,
                (project_id, now, clean_task_id),
            )
        else:
            has_conflict_history = conn.execute(
                "SELECT 1 FROM task_messages WHERE task_id = ? AND project_id != ? LIMIT 1",
                (clean_task_id, project_id),
            ).fetchone()
            if has_conflict_history is not None:
                raise ValueError("task_has_history_cannot_rebind")
            conn.execute(
                """
                INSERT INTO task_projects (task_id, project_id, assigned_at)
                VALUES (?, ?, ?)
                """,
                (clean_task_id, project_id, now),
            )
    return {
        "task_id": clean_task_id,
        "project_id": project_id,
        "assigned_at": now,
    }


def append_message(
    conn: sqlite3.Connection,
    project_id: str,
    task_id: str,
    sender_role: str,
    msg_kind: str,
    *,
    title: str = "",
    body: str = "",
    meta: dict | None = None,
) -> dict:
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.match(project_id):
        raise ValueError("invalid_project_id")
    clean_task_id = _validate_task_id(task_id)
    clean_role = _non_empty_text(sender_role, "sender_role", MAX_ROLE)
    clean_kind = _non_empty_text(msg_kind, "msg_kind", MAX_KIND)
    clean_title = _optional_text(title, "title", MAX_TITLE).strip()
    clean_body = _optional_text(body, "body", MAX_BODY, allow_newlines=True)
    if meta is not None and not isinstance(meta, dict):
        raise ValueError("meta_must_be_dict")
    meta_json = json.dumps(meta or {}, ensure_ascii=False, separators=(",", ":"))
    now = _utc_now()

    with _write_tx(conn):
        proj_exists = conn.execute(
            "SELECT 1 FROM projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if proj_exists is None:
            raise ValueError("unknown_project")

        owner_row = conn.execute(
            "SELECT project_id FROM task_projects WHERE task_id = ?",
            (clean_task_id,),
        ).fetchone()
        if owner_row is None and _tasks_table_has_task_id(conn):
            in_tasks = conn.execute(
                "SELECT 1 FROM tasks WHERE task_id = ? LIMIT 1",
                (clean_task_id,),
            ).fetchone()
            if in_tasks is not None:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO task_projects (task_id, project_id, assigned_at)
                    VALUES (?, ?, ?)
                    """,
                    (clean_task_id, DEFAULT_PROJECT_ID, now),
                )
        conn.execute(
            """
            INSERT OR IGNORE INTO task_projects (task_id, project_id, assigned_at)
            VALUES (?, ?, ?)
            """,
            (clean_task_id, project_id, now),
        )
        owner_row = conn.execute(
            "SELECT project_id FROM task_projects WHERE task_id = ?",
            (clean_task_id,),
        ).fetchone()
        if owner_row is None or owner_row[0] != project_id:
            raise ValueError("task_project_mismatch")

        cur = conn.execute(
            """
            INSERT INTO task_messages (
                project_id, task_id, sender_role, msg_kind, title, body, meta_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (clean_project := project_id, clean_task_id, clean_role, clean_kind, clean_title, clean_body, meta_json, now),
        )
        msg_id = cur.lastrowid
        row = conn.execute(
            """
            SELECT id, project_id, task_id, sender_role, msg_kind, title, body, meta_json, created_at
            FROM task_messages
            WHERE id = ?
            """,
            (msg_id,),
        ).fetchone()
    assert row is not None and clean_project == project_id
    return _row_to_message(row)


def list_messages(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    task_id: str | None = None,
    since_id: int = 0,
    limit: int = 100,
) -> list[dict]:
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.match(project_id):
        raise ValueError("invalid_project_id")
    if task_id is not None:
        task_id = _validate_task_id(task_id)
    if type(since_id) is not int or since_id < 0:
        raise ValueError("invalid_since_id")
    if type(limit) is not int or limit < 1 or limit > MAX_LIMIT:
        raise ValueError("invalid_limit")

    if task_id is not None:
        rows = conn.execute(
            """
            SELECT m.id, m.project_id, m.task_id, m.sender_role, m.msg_kind,
                   m.title, m.body, m.meta_json, m.created_at
            FROM task_messages m
            JOIN task_projects tp
              ON tp.task_id = m.task_id AND tp.project_id = m.project_id
            WHERE m.project_id = ? AND m.task_id = ? AND m.id > ?
            ORDER BY m.id ASC
            LIMIT ?
            """,
            (project_id, task_id, since_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT m.id, m.project_id, m.task_id, m.sender_role, m.msg_kind,
                   m.title, m.body, m.meta_json, m.created_at
            FROM task_messages m
            JOIN task_projects tp
              ON tp.task_id = m.task_id AND tp.project_id = m.project_id
            WHERE m.project_id = ? AND m.id > ?
            ORDER BY m.id ASC
            LIMIT ?
            """,
            (project_id, since_id, limit),
        ).fetchall()
    return [_row_to_message(row) for row in rows]


def _row_to_task_state(row: sqlite3.Row | tuple) -> dict:
    return {
        "task_id": row[0],
        "project_id": row[1],
        "archived": bool(row[2]),
        "deleted": bool(row[3]),
        "title": row[4] or "",
        "updated_at": row[5],
        "display_title": row[6] or "",
    }


def list_workbench_task_states(conn: sqlite3.Connection) -> dict[str, dict]:
    rows = conn.execute(
        """
        SELECT task_id, project_id, archived, deleted, title, updated_at, display_title,
               request_id, start_state, origin_deployment, snapshot_json <> ''
        FROM workbench_task_state
        """
    ).fetchall()
    last_msgs = {
        row[0]: row[1]
        for row in conn.execute("SELECT task_id, MAX(created_at) FROM task_messages GROUP BY task_id")
        if row[0] and row[1]
    }
    out: dict[str, dict] = {}
    for row in rows:
        base = _row_to_task_state(row)
        last_msg = last_msgs.get(row[0], "")
        updated = base["updated_at"] or ""
        last_activity = max(updated, last_msg) if (updated or last_msg) else ""
        out[row[0]] = {
            **base,
            "origin_deployment": row[9],
            "has_snapshot": bool(row[10]),
            **({"last_message_at": last_msg} if last_msg else {}),
            **({"last_activity_at": last_activity} if last_activity else {}),
            **({"request_id": row[7]} if row[7] else {}),
            **({"start_state": row[8]} if row[8] else {}),
        }
    return out


MAX_HISTORY_SNAPSHOT_BYTES = 128 * 1024
HISTORY_TASK_RE = re.compile(r"(?:live:)?(TASK-[A-F0-9]{8})")
HISTORY_DEPLOYMENT_RE = re.compile(r"DEP-SIX-PROD-[a-f0-9]{8}")
_HISTORICAL_PHASES = frozenset(("已验收", "已验收 · 当前待核", "已取消",
                               "工单已结束 · 未验收", "工单已结束", "失败"))


def history_snapshot(raw, task_ref, project_id):
    """Retain only the terminal, public board projection used for history playback."""
    if isinstance(raw, str):
        if len(raw) > MAX_HISTORY_SNAPSHOT_BYTES:
            return ""
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return ""
    if not isinstance(raw, dict) or not isinstance(raw.get("task"), dict):
        return ""
    task = raw["task"]
    stage = task.get("stage")
    if (task_ref != task.get("id") or not isinstance(stage, dict)
            or stage.get("label") not in _HISTORICAL_PHASES or not isinstance(raw.get("agents"), list)):
        return ""
    replay = {"task": {key: value for key, value in task.items() if key not in ("finalApproval", "pause")},
              "agents": raw["agents"], "projectId": project_id, "snapshotAt": raw.get("snapshotAt")}
    try:
        wire = json.dumps(replay, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return wire if len(wire.encode("utf-8")) <= MAX_HISTORY_SNAPSHOT_BYTES else ""
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return ""


def saved_history(conn, task_ref):
    match = HISTORY_TASK_RE.fullmatch(task_ref)
    if not match:
        return None
    return conn.execute(
        "SELECT origin_deployment,project_id,snapshot_json,deleted FROM workbench_task_state "
        "WHERE task_id=? AND origin_deployment<>''", (match[1],),
    ).fetchone()


def reserve_cli_dispatch(conn, *, request_id, project_id, title, original, frozen):
    """Commit the local draft and its notes before any coordinator submission."""
    with _write_tx(conn):
        assign_task_project(conn, request_id, project_id)
        conn.execute(
            "INSERT INTO workbench_task_state "
            "(task_id, project_id, title, updated_at, request_id, start_state, dispatch_json) "
            "VALUES (?, ?, ?, ?, ?, 'submitting', ?)",
            (request_id, project_id, title, _utc_now(), request_id, json.dumps(frozen, ensure_ascii=False)),
        )
        append_message(conn, project_id, request_id, "user", "user_followup", body=original,
                       meta={"source": "cli_agent", "deliveredToHosts": False})
        blueprint = frozen["draft"]
        summary = "\n".join(f"{role} · {description}" for role, description in blueprint["plan"].items())
        for label in ("exclusivePaths", "modelOverrides", "effortOverrides", "executionModes"):
            if blueprint.get(label):
                summary += "\n" + label + " " + json.dumps(blueprint[label], ensure_ascii=False)
        if blueprint.get("goal"):
            summary = "范围：" + blueprint["scope"] + "\n\n" + summary
        for offset in range(0, len(summary), MAX_BODY):
            append_message(conn, project_id, request_id, "user", "user_followup",
                           body=summary[offset:offset + MAX_BODY],
                           meta={"source": "cli_agent", "deliveredToHosts": False,
                                 "cliPlan": {"plan": blueprint["plan"], "leadRole": blueprint["leadRole"],
                                             "executionModes": blueprint["executionModes"]}})
        append_message(conn, project_id, request_id, "user", "user_followup",
                       body=f"CLI 起跑请求 {request_id}",
                       meta={"source": "cli_agent", "requestId": request_id, "deliveredToHosts": False})


def observe_cli_dispatch(conn, request_id, state, live_ref=""):
    """Project the protected start receipt onto the same local conversation."""
    row = conn.execute(
        "SELECT task_id, project_id, start_state FROM workbench_task_state WHERE request_id=?", (request_id,),
    ).fetchone()
    if (not row or row[2] in ("committed", "expired", "stale", "rejected", "cancelled")
            or row[2] == state or (row[2] == "queued" and state == "pending")):
        return None
    task_id, project_id, _ = row
    if live_ref and live_ref != task_id:
        target = conn.execute(
            "SELECT project_id, request_id, display_title, archived, deleted, updated_at "
            "FROM workbench_task_state WHERE task_id=?", (live_ref,),
        ).fetchone()
        owner = conn.execute("SELECT project_id FROM task_projects WHERE task_id=?", (live_ref,)).fetchone()
        if (target and (target[0] != project_id or target[1] not in ("", request_id))) or (owner and owner[0] != project_id):
            raise ValueError("task_project_mismatch")
        if target:
            conn.execute(
                "UPDATE workbench_task_state SET archived=?, deleted=?, "
                "display_title=CASE WHEN ? != '' AND (display_title='' OR updated_at<=?) "
                "THEN ? ELSE display_title END WHERE request_id=?",
                (target[3], target[4], target[2], target[5], target[2], request_id),
            )
            conn.execute("DELETE FROM workbench_task_state WHERE task_id=?", (live_ref,))
        assign_task_project(conn, live_ref, project_id)
        conn.execute("UPDATE task_messages SET task_id=? WHERE task_id=? AND project_id=?",
                     (live_ref, task_id, project_id))
        conn.execute("DELETE FROM task_projects WHERE task_id=? AND project_id=?", (task_id, project_id))
        conn.execute(
            "UPDATE workbench_task_state SET task_id=? WHERE request_id=?", (live_ref, request_id),
        )
        task_id = live_ref
    conn.execute("UPDATE workbench_task_state SET start_state=?, updated_at=? WHERE request_id=?",
                 (state, _utc_now(), request_id))
    return project_id, task_id


def rename_workbench_task(
    conn: sqlite3.Connection, task_id: str, project_id: str, title: str,
) -> dict:
    task_id = _validate_task_id(task_id)
    project_id = _validate_project_id(project_id)
    title = _non_empty_text(title, "title", MAX_NAME)
    with _write_tx(conn):
        project = get_project(conn, project_id)
        if project is None:
            raise ValueError("unknown_project")
        owner = conn.execute("SELECT project_id FROM task_projects WHERE task_id = ?", (task_id,)).fetchone()
        state = conn.execute(
            "SELECT project_id, deleted FROM workbench_task_state WHERE task_id = ?", (task_id,)
        ).fetchone()
        if state and state[1]:
            raise ValueError("task_deleted")
        if (state and state[0] != project_id) or (not state and owner and owner[0] != project_id):
            raise ValueError("project_id_mismatch")
        already_owned = bool((state and state[0] == project_id) or (owner and owner[0] == project_id))
        if project["archived"] and not already_owned:
            raise ValueError("target_project_archived")
        row = conn.execute(
            """
            INSERT INTO workbench_task_state (task_id, project_id, archived, deleted, display_title, updated_at)
            VALUES (?, ?, 0, 0, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET display_title = excluded.display_title, updated_at = excluded.updated_at
            RETURNING task_id, project_id, archived, deleted, title, updated_at, display_title
            """,
            (task_id, project_id, title, _utc_now()),
        ).fetchone()
    return _row_to_task_state(row)


def move_task_to_project(
    conn: sqlite3.Connection,
    task_id: str,
    target_project_id: str,
    *,
    title: str = "",
) -> dict:
    clean_task_id = _validate_task_id(task_id)
    if not isinstance(target_project_id, str) or not _PROJECT_ID_RE.match(target_project_id):
        raise ValueError("invalid_project_id")
    clean_title = _optional_text(title, "title", MAX_TITLE).strip()
    now = _utc_now()
    with _write_tx(conn):
        proj = conn.execute(
            "SELECT archived FROM projects WHERE project_id = ?",
            (target_project_id,),
        ).fetchone()
        if proj is None:
            raise ValueError("unknown_project")
        if bool(proj[0]):
            raise ValueError("target_project_archived")
        conn.execute(
            """
            INSERT INTO task_projects (task_id, project_id, assigned_at)
            VALUES (?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET project_id = excluded.project_id
            """,
            (clean_task_id, target_project_id, now),
        )
        conn.execute(
            "UPDATE task_messages SET project_id = ? WHERE task_id = ?",
            (target_project_id, clean_task_id),
        )
        conn.execute(
            """
            INSERT INTO workbench_task_state (task_id, project_id, archived, deleted, title, updated_at)
            VALUES (?, ?, 0, 0, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                project_id = excluded.project_id,
                archived = 0,
                deleted = 0,
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE workbench_task_state.title END,
                updated_at = excluded.updated_at
            """,
            (clean_task_id, target_project_id, clean_title, now),
        )
        row = conn.execute(
            """
            SELECT task_id, project_id, archived, deleted, title, updated_at, display_title
            FROM workbench_task_state
            WHERE task_id = ?
            """,
            (clean_task_id,),
        ).fetchone()
    assert row is not None
    return _row_to_task_state(row)


def set_task_archived(
    conn: sqlite3.Connection,
    task_id: str,
    archived: bool,
    *,
    project_id: str | None = None,
    title: str = "",
) -> dict:
    clean_task_id = _validate_task_id(task_id)
    if project_id is not None and (not isinstance(project_id, str) or not _PROJECT_ID_RE.match(project_id)):
        raise ValueError("invalid_project_id")
    clean_title = _optional_text(title, "title", MAX_TITLE).strip()
    now = _utc_now()
    with _write_tx(conn):
        deleted = conn.execute("SELECT deleted FROM workbench_task_state WHERE task_id=?", (clean_task_id,)).fetchone()
        if deleted and deleted[0]:
            raise ValueError("task_deleted")
        owner = project_id
        if owner is not None:
            proj_row = conn.execute(
                "SELECT 1 FROM projects WHERE project_id = ?",
                (owner,),
            ).fetchone()
            if proj_row is None:
                raise ValueError("unknown_project")
        else:
            tp = conn.execute(
                "SELECT project_id FROM task_projects WHERE task_id = ?",
                (clean_task_id,),
            ).fetchone()
            owner = tp[0] if tp is not None else DEFAULT_PROJECT_ID
        conn.execute(
            """
            INSERT INTO workbench_task_state (task_id, project_id, archived, deleted, title, updated_at)
            VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                archived = excluded.archived,
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE workbench_task_state.title END,
                updated_at = excluded.updated_at
            """,
            (clean_task_id, owner, 1 if archived else 0, clean_title, now),
        )
        row = conn.execute(
            """
            SELECT task_id, project_id, archived, deleted, title, updated_at, display_title
            FROM workbench_task_state
            WHERE task_id = ?
            """,
            (clean_task_id,),
        ).fetchone()
    assert row is not None
    return _row_to_task_state(row)


def delete_workbench_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    project_id: str | None = None,
    delete_messages: bool = True,
) -> dict:
    clean_task_id = _validate_task_id(task_id)
    if project_id is not None and (not isinstance(project_id, str) or not _PROJECT_ID_RE.match(project_id)):
        raise ValueError("invalid_project_id")
    now = _utc_now()
    with _write_tx(conn):
        owner = project_id
        if owner is not None:
            proj_row = conn.execute(
                "SELECT 1 FROM projects WHERE project_id = ?",
                (owner,),
            ).fetchone()
            if proj_row is None:
                raise ValueError("unknown_project")
        else:
            tp = conn.execute(
                "SELECT project_id FROM task_projects WHERE task_id = ?",
                (clean_task_id,),
            ).fetchone()
            owner = tp[0] if tp is not None else DEFAULT_PROJECT_ID
        if delete_messages:
            if project_id is not None:
                conn.execute("DELETE FROM task_messages WHERE task_id = ? AND project_id = ?", (clean_task_id, owner))
            else:
                conn.execute("DELETE FROM task_messages WHERE task_id = ?", (clean_task_id,))
        conn.execute(
            """
            INSERT INTO workbench_task_state (task_id, project_id, archived, deleted, title, updated_at)
            VALUES (?, ?, 0, 1, '', ?)
            ON CONFLICT(task_id) DO UPDATE SET
                deleted = 1,
                archived = 0,
                title = CASE WHEN origin_deployment <> '' THEN '' ELSE workbench_task_state.title END,
                display_title = CASE WHEN origin_deployment <> '' THEN '' ELSE workbench_task_state.display_title END,
                dispatch_json = CASE WHEN origin_deployment <> '' THEN '' ELSE workbench_task_state.dispatch_json END,
                snapshot_json = '',
                updated_at = excluded.updated_at
            """,
            (clean_task_id, owner, now),
        )
        row = conn.execute(
            """
            SELECT task_id, project_id, archived, deleted, title, updated_at, display_title
            FROM workbench_task_state
            WHERE task_id = ?
            """,
            (clean_task_id,),
        ).fetchone()
    assert row is not None
    return _row_to_task_state(row)
