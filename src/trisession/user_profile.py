"""Persist non-credential workbench preferences across production deployments."""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time

from . import admin_auth, cc_switch_engine as paths, cli_session, model_probe, project_store
from .admin_auth import verify_protected_path
from .shared_task_start import EXECUTION_MODE_ROLES

SCHEMA = "teamup.user_profile.v1"
MAX_BYTES = 256 * 1024
_LEGACY_NAME = re.compile(r"DEP-SIX-PROD-[a-f0-9]{8}\.sqlite3")


def _empty():
    return {"schema": SCHEMA, "roleModels": {}, "hostModes": {}, "projects": []}


def _sid():
    sid = paths._current_user_sid()
    if not sid:
        raise PermissionError("user_profile_identity_unavailable")
    return sid


def _verify_root(root, sid):
    paths._assert_no_reparse_ancestors(root)
    anchor = root.resolve(strict=True)
    if not verify_protected_path(anchor, service_sid=sid):
        raise PermissionError("user_profile_parent_unverified")
    return anchor


def workbench_database(profile_path, filename):
    """Keep the workbench database feeding the profile in a protected directory."""
    if not _LEGACY_NAME.fullmatch(filename):
        raise ValueError("user_profile_invalid_workbench_name")
    root = profile_path.parent / "workbench"
    paths._ensure_dir_pinned(root, owner_only_dacl=True)
    sid = _sid()
    root = _verify_root(root, sid)
    cli_session.check_acl(root, sid, flags=3)
    path = root / filename
    if os.path.lexists(path) and not verify_protected_path(path, service_sid=sid, private=True, exact_trust=True):
        raise PermissionError("user_profile_workbench_unverified")
    return path


def read(path):
    if not path.is_absolute():
        raise ValueError("user_profile_invalid_path")
    sid = _sid()
    paths._assert_no_reparse_ancestors(path)
    path.stat()
    path = _verify_root(path.parent, sid) / path.name
    with paths._pinned_open_dir(path.parent):
        cli_session.check_acl(path, sid, flags=0)
        raw = paths._pinned_read_bytes(path, expected_root=path.parent, max_bytes=MAX_BYTES)
    data = json.loads(raw.decode("utf-8"))
    if (not isinstance(data, dict) or set(data) != set(_empty()) or data["schema"] != SCHEMA
            or not isinstance(data["roleModels"], dict) or not isinstance(data["hostModes"], dict)
            or not isinstance(data["projects"], list)):
        raise ValueError("user_profile_bad_schema")
    return data


@contextmanager
def _stage_profile(path, data):
    sid = _sid()
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if not path.is_absolute() or len(raw) > MAX_BYTES:
        raise ValueError("user_profile_invalid_size_or_path")
    paths._ensure_dir_pinned(path.parent, owner_only_dacl=True)
    path = _verify_root(path.parent, sid) / path.name
    if os.path.lexists(path):
        paths._assert_no_reparse_ancestors(path)
        cli_session.check_acl(path, sid, flags=0)
    with paths._pinned_open_dir(path.parent):
        with tempfile.TemporaryDirectory(prefix=".profile-stage-", dir=path.parent) as name:
            stage = Path(name)
            paths._set_owner_only_dacl(stage, is_dir=True)
            cli_session.check_acl(stage, sid, flags=3)
            staged = stage / path.name
            paths._atomic_write_bytes(staged, raw, expected_root=stage, owner_only_dacl=True)
            cli_session.check_acl(staged, sid, flags=0)
            def publish():
                os.replace(staged, path)
                cli_session.check_acl(path, sid, flags=0)

            yield publish


def _write(path, data):
    with _stage_profile(path, data) as publish:
        publish()


def _model(role, model, effort):
    if role not in model_probe.ROLE_MODEL_CATALOG_ROLES:
        return None
    model = model_probe._valid_model_id(model)
    if not model or (effort is not None and
                     (role not in model_probe.ROLE_EFFORT_OVERRIDES or not isinstance(effort, str)
                      or effort not in model_probe.REASONING_EFFORTS)):
        return None
    return {"modelId": model, "effort": effort}


def _project(row):
    from .dispatch_spec import normalize_readonly_mounts

    if not isinstance(row, dict) or set(row) - {"readonlyMounts"} != {
        "projectId", "name", "workspacePath", "repoBranch", "archived",
    }:
        return None
    try:
        mounts = normalize_readonly_mounts(row.get("readonlyMounts", []))
        pid = row["projectId"]
        if (not isinstance(pid, str) or pid == project_store.DEFAULT_PROJECT_ID
                or type(row["archived"]) is not bool):
            return None
        return {
            "projectId": project_store._validate_project_id(pid),
            "name": project_store._non_empty_text(row["name"], "name", project_store.MAX_NAME),
            "workspacePath": project_store._workspace_path(row["workspacePath"]),
            "repoBranch": project_store._optional_text(row["repoBranch"], "repo_branch", project_store.MAX_NAME).strip(),
            "archived": row["archived"],
            **({"readonlyMounts": mounts} if mounts else {}),
        }
    except ValueError:
        return None


def _collect(conn):
    out = _empty()
    tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "workbench_role_models" in tables:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(workbench_role_models)")}
        effort = "effort" if "effort" in columns else "NULL"
        for role, model, level in conn.execute(f"SELECT role,model_id,{effort} FROM workbench_role_models"):
            if (item := _model(role, model, level)) is not None:
                out["roleModels"][role] = item
    if "workbench_host_modes" in tables:
        out["hostModes"] = {role: mode for role, mode in conn.execute("SELECT role, mode FROM workbench_host_modes")
                            if role in EXECUTION_MODE_ROLES and mode in ("cli", "desktop")}
    if "projects" in tables:
        for pid, name, workspace, branch, archived in conn.execute(
                "SELECT project_id,name,workspace_path,repo_branch,archived FROM projects "
                "WHERE project_id<>? ORDER BY created_at,project_id", (project_store.DEFAULT_PROJECT_ID,)):
            try:
                mounts = project_store.project_readonly_mounts(conn, pid)
            except (ValueError, sqlite3.Error):
                mounts = []
            if (row := _project(dict(projectId=pid, name=name, workspacePath=workspace, repoBranch=branch,
                                    archived=archived == 1, readonlyMounts=mounts))) is not None:
                out["projects"].append(row)
    return out


def _legacy_path_protected(path, sid):
    # This deployment's legacy workbench lives under Windows Temp, whose
    # inherited OWNER RIGHTS ACE grants rights to the already verified owner.
    # It is not a grant to a different local account.
    info = admin_auth.read_path_security_info(path)
    owners = set(admin_auth._TRUSTED_INSTALL_OWNERS) | {sid}
    trusted = owners | {"S-1-3-4"}
    return (info["exists"] and info["ownerSid"] in owners and not info["isReparse"]
            and not info["reparseAncestors"]
            and Path(info["realPath"]) == path
            and admin_auth._path_access_is_protected(
                path, trusted, admin_auth._MODIFY_RIGHTS, include_inherited_targets=info["isDir"])
            and all(admin_auth._path_access_is_protected(
                ancestor, trusted | {admin_auth._WINDOWS_INSTALLER_ANCESTOR}, admin_auth._REPLACE_CHILD_RIGHTS)
                for ancestor in path.parents))


def _legacy(current_path):
    sid = _sid()
    paths._assert_no_reparse_ancestors(current_path.parent)
    try:
        parent = current_path.parent.resolve(strict=True)
    except FileNotFoundError:
        return _empty()
    if not _legacy_path_protected(parent, sid):
        raise PermissionError("user_profile_legacy_parent_unverified")
    candidates = []
    for entry in parent.iterdir():
        if entry.name.casefold() == current_path.name.casefold() or not _LEGACY_NAME.fullmatch(entry.name):
            continue
        try:
            paths._assert_no_reparse_ancestors(entry)
            if not _legacy_path_protected(entry, sid):
                continue
            stamp = entry.stat()
            if stamp.st_nlink != 1 or not entry.is_file():
                continue
            candidates.append((stamp.st_mtime_ns, entry))
        except OSError:
            continue
    for _, entry in sorted(candidates, reverse=True):
        try:
            # These workbench databases use rollback journaling. Reject a
            # legacy WAL rather than silently reading a checkpointed revision.
            if os.path.lexists(str(entry) + "-wal"):
                continue
            with paths._provider_database(entry, readonly=True) as old:
                old.execute("PRAGMA query_only=ON")
                old.execute("BEGIN")
                return _collect(old)
        except (OSError, ValueError, sqlite3.Error):
            continue
    return _empty()


@contextmanager
def _inert_database(origin):
    sidecars = [Path(str(origin) + suffix) for suffix in ("-wal", "-journal")]
    if any(os.path.lexists(item) for item in sidecars):
        raise ValueError("user_profile_legacy_invalid_source")
    raw = paths._pinned_read_bytes(origin, expected_root=origin.parent, max_bytes=64 * 1024 * 1024)
    if any(os.path.lexists(item) for item in sidecars):
        raise ValueError("user_profile_legacy_invalid_source")
    with closing(sqlite3.connect(":memory:")) as snapshot:
        snapshot.deserialize(raw)
        snapshot.execute("PRAGMA trusted_schema=OFF")
        snapshot.execute("PRAGMA query_only=ON")
        yield snapshot


def inspect_legacy(source, *, legacy_root, current_db):
    """Read only an inert, bounded copy from the explicitly selected legacy workbench."""
    if source is not None:
        origin = Path(project_store._workspace_path(source))
        candidates = [origin]
    else:
        paths._assert_no_reparse_ancestors(legacy_root)
        candidates = sorted(
            (entry for entry in legacy_root.iterdir()
             if _LEGACY_NAME.fullmatch(entry.name) and entry.name != current_db.name
             and entry.is_file()),
            key=lambda entry: entry.stat().st_mtime_ns, reverse=True,
        )
    if not candidates:
        raise FileNotFoundError("user_profile_legacy_not_found")
    origin = candidates[0]
    if (not origin.is_absolute() or not _LEGACY_NAME.fullmatch(origin.name)
            or origin == current_db or any(os.path.lexists(str(origin) + suffix)
                                          for suffix in ("-wal", "-journal"))):
        raise ValueError("user_profile_legacy_invalid_source")
    with _inert_database(origin) as snapshot:
        data = _collect(snapshot)
    if not any(data[key] for key in ("roleModels", "hostModes", "projects")):
        raise ValueError("user_profile_legacy_empty")
    digest = hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":")).encode("utf-8")).hexdigest()
    data.pop("schema")
    return data, digest


def apply_legacy(conn, profile_path, data, digest, confirmation):
    if (not isinstance(confirmation, str) or not re.fullmatch(r"[a-f0-9]{64}", confirmation)
            or not hmac.compare_digest(digest, confirmation)):
        raise ValueError("user_profile_legacy_source_changed")
    with ExitStack() as temp:
        with project_store._write_tx(conn):
            _import(conn, data, explicit=True)
            conn.execute("INSERT OR REPLACE INTO workbench_meta VALUES ('profile_seeded','1')")
            publish = temp.enter_context(_stage_profile(profile_path, _collect(conn)))
        try:
            publish()
        except OSError:
            # The active workbench committed. A repeat with the same preview
            # safely retries publication of the cross-version profile.
            return False
    return True


def _import(conn, data, *, explicit=False):
    now = int(time.time())
    for role, item in data["roleModels"].items():
        if isinstance(item, dict) and set(item) == {"modelId", "effort"}:
            model = _model(role, item["modelId"], item["effort"])
            if model:
                sql = ("INSERT INTO workbench_role_models VALUES (?,?,?,?) "
                       "ON CONFLICT(role) DO UPDATE SET model_id=excluded.model_id, effort=excluded.effort, "
                       "updated_at=excluded.updated_at" if explicit else
                       "INSERT OR IGNORE INTO workbench_role_models VALUES (?,?,?,?)")
                conn.execute(sql, (role, model["modelId"], model["effort"], now))
    for role, mode in data["hostModes"].items():
        if role in EXECUTION_MODE_ROLES and mode in ("cli", "desktop"):
            conn.execute(("INSERT OR REPLACE" if explicit else "INSERT OR IGNORE") +
                         " INTO workbench_host_modes VALUES (?,?)", (role, mode))
    for record in data["projects"]:
        row = _project(record)
        existing = project_store.get_project(conn, row["projectId"]) if row else None
        if explicit and existing and os.path.normcase(existing["workspace_path"]) != os.path.normcase(row["workspacePath"]):
            raise ValueError("project_id_conflict")
        if row and existing is None:
            project_store.create_project(conn, row["name"], row["workspacePath"], project_id=row["projectId"],
                                         repo_branch=row["repoBranch"])
            if row.get("readonlyMounts"):
                project_store.set_project_readonly_mounts(conn, row["projectId"], row["readonlyMounts"])
            if row["archived"]:
                conn.execute("UPDATE projects SET archived=1 WHERE project_id=?", (row["projectId"],))


def seed(conn, database_path, profile_path, *, legacy_root=None):
    """Seed at most once per ledger. Invalid profiles are neither replaced nor marked seeded."""
    conn.execute("CREATE TABLE IF NOT EXISTS workbench_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    if conn.execute("SELECT 1 FROM workbench_meta WHERE key='profile_seeded' AND value='1'").fetchone():
        return
    current = _collect(conn)
    has_local = any(current[key] for key in ("roleModels", "hostModes", "projects"))
    try:
        data = read(profile_path)
    except FileNotFoundError:
        data = current
        if not has_local:
            try:
                data = _legacy(legacy_root / database_path.name if legacy_root else database_path)
            except PermissionError:
                return "legacy_untrusted"
        _write(profile_path, data)
    with project_store._write_tx(conn):
        if not has_local:
            _import(conn, data)
        conn.execute("INSERT OR REPLACE INTO workbench_meta VALUES ('profile_seeded','1')")
    return "seeded"


def seed_history(conn, database_path):
    """Import inert conversations once. No protected hub ledger is opened."""
    if not database_path.is_absolute() or not _LEGACY_NAME.fullmatch(database_path.name):
        raise ValueError("user_profile_invalid_workbench_name")
    conn.execute("CREATE TABLE IF NOT EXISTS workbench_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    if conn.execute("SELECT 1 FROM workbench_meta WHERE key='history_seeded' AND value='1'").fetchone():
        return
    sid = _sid()
    parent = _verify_root(database_path.parent, sid)
    cli_session.check_acl(parent, sid, flags=3)
    with paths._pinned_open_dir(parent):
        candidates = []
        for entry in parent.iterdir():
            if entry.name == database_path.name or not _LEGACY_NAME.fullmatch(entry.name):
                continue
            try:
                stamp = entry.lstat()
                if not entry.is_symlink() and entry.is_file():
                    candidates.append((stamp.st_mtime_ns, entry))
            except OSError:
                continue
        with project_store._write_tx(conn):
            seen = {match[1] for (key,) in conn.execute("SELECT task_id FROM workbench_task_state")
                    if (match := project_store.HISTORY_TASK_RE.fullmatch(key))}
            projects = {row[0] for row in conn.execute("SELECT project_id FROM projects")}
            remaining = 5000
            for _, entry in sorted(candidates, reverse=True)[:12]:
                try:
                    paths._assert_no_reparse_ancestors(entry)
                    stamp = entry.lstat()
                    if (stamp.st_nlink != 1 or stamp.st_size > 64 * 1024 * 1024
                            or not verify_protected_path(entry, service_sid=sid, private=True, exact_trust=True)):
                        continue
                    next_seen = set(seen)
                    with _inert_database(entry) as old, project_store._write_tx(conn):
                        used = _inherit_conversations(conn, old, entry.stem, next_seen, projects, remaining)
                    seen, remaining = next_seen, remaining - used
                except (OSError, ValueError, sqlite3.Error, TypeError):
                    continue
            conn.execute("INSERT OR REPLACE INTO workbench_meta VALUES ('history_seeded','1')")


def _inherit_conversations(conn, old, deployment, seen, projects, remaining):
    tables = {row[1] for row in old.execute("PRAGMA table_list") if row[2] == "table" and row[0] == "main"}
    if "workbench_task_state" not in tables:
        return 0
    columns = {row[1] for row in old.execute("PRAGMA table_info(workbench_task_state)")}
    optional = ", ".join(key if key in columns else "''" for key in (
        "display_title", "origin_deployment", "dispatch_json", "snapshot_json",
    ))
    imported = 0
    for record in old.execute(
        "SELECT task_id,project_id,archived,deleted,title,updated_at," + optional
        + " FROM workbench_task_state ORDER BY deleted DESC, updated_at DESC, task_id",
    ):
        old_id, project_id, archived, deleted, title, updated, display, origin, dispatch, snapshot = record
        match = project_store.HISTORY_TASK_RE.fullmatch(old_id) if isinstance(old_id, str) else None
        if not match or match[1] in seen or deleted not in (0, 1):
            continue
        task_id = match[1]
        seen.add(task_id)
        if project_id not in projects:
            if not deleted:
                continue
            project_id = project_store.DEFAULT_PROJECT_ID
        if not isinstance(origin, str) or not project_store.HISTORY_DEPLOYMENT_RE.fullmatch(origin):
            origin = deployment
        if deleted:
            title = display = dispatch = snapshot = ""
        else:
            title = title[:160] if isinstance(title, str) else ""
            display = display[:160] if isinstance(display, str) else ""
            dispatch = dispatch if isinstance(dispatch, str) and len(dispatch) <= 128 * 1024 else ""
            snapshot = project_store.history_snapshot(snapshot, task_id, project_id)
        updated = updated if isinstance(updated, str) and updated else project_store._utc_now()
        change = conn.execute(
            "INSERT OR IGNORE INTO workbench_task_state "
            "(task_id,project_id,archived,deleted,title,updated_at,display_title,start_state,origin_deployment,"
            "dispatch_json,snapshot_json) VALUES (?,?,?,?,?,?,?,'historical',?,?,?)",
            (task_id, project_id, int(archived == 1), deleted, title, updated,
             display, origin, dispatch, snapshot),
        )
        if not change.rowcount or deleted:
            continue
        conn.execute("INSERT OR IGNORE INTO task_projects VALUES (?,?,?)",
                     (task_id, project_id, updated))
        if remaining <= imported or "task_messages" not in tables:
            continue
        alias = "live:" + task_id
        messages = old.execute(
            "SELECT sender_role,msg_kind,title,body,meta_json,created_at FROM task_messages "
            "WHERE project_id=? AND task_id IN (?,?) ORDER BY id LIMIT ?",
            (project_id, task_id, alias, min(500, remaining - imported)),
        )
        for message in messages:
            if not all(isinstance(value, str) for value in message):
                continue
            sender, kind, title, body, raw_meta, created = message
            try:
                meta = json.loads(raw_meta)
                raw_meta = json.dumps(meta if isinstance(meta, dict) else {}, ensure_ascii=False,
                                      allow_nan=False, separators=(",", ":"))
                raw_meta.encode("utf-8")
            except (ValueError, RecursionError):
                raw_meta = "{}"
            conn.execute(
                "INSERT INTO task_messages (project_id,task_id,sender_role,msg_kind,title,body,meta_json,created_at) "
                "VALUES (?,?,?,?,?,?,?,?)", (project_id, task_id, sender, kind, title, body, raw_meta, created),
            )
            imported += 1
    return imported


def synchronize(conn, path):
    _write(path, _collect(conn))
    conn.execute("INSERT OR REPLACE INTO workbench_meta VALUES ('profile_seeded','1')")
    conn.commit()

