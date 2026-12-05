"""Persist non-credential workbench preferences across production deployments."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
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
    root = _verify_root(root, _sid())
    path = root / filename
    if os.path.lexists(path) and not verify_protected_path(path, service_sid=_sid()):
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


def _write(path, data):
    sid = _sid()
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if not path.is_absolute() or len(raw) > MAX_BYTES:
        raise ValueError("user_profile_invalid_size_or_path")
    paths._ensure_dir_pinned(path.parent, owner_only_dacl=True)
    path = _verify_root(path.parent, sid) / path.name
    if os.path.lexists(path):
        paths._assert_no_reparse_ancestors(path)
        cli_session.check_acl(path, sid, flags=0)
    paths._atomic_write_bytes(path, raw, expected_root=path.parent, owner_only_dacl=True)
    cli_session.check_acl(path, sid, flags=0)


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
    if not isinstance(row, dict) or set(row) != {"projectId", "name", "workspacePath", "repoBranch", "archived"}:
        return None
    try:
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
            if (row := _project(dict(projectId=pid, name=name, workspacePath=workspace, repoBranch=branch,
                                    archived=archived == 1))) is not None:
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


def _import(conn, data):
    now = int(time.time())
    for role, item in data["roleModels"].items():
        if isinstance(item, dict) and set(item) == {"modelId", "effort"}:
            model = _model(role, item["modelId"], item["effort"])
            if model:
                conn.execute("INSERT OR IGNORE INTO workbench_role_models VALUES (?,?,?,?)",
                             (role, model["modelId"], model["effort"], now))
    for role, mode in data["hostModes"].items():
        if role in EXECUTION_MODE_ROLES and mode in ("cli", "desktop"):
            conn.execute("INSERT OR IGNORE INTO workbench_host_modes VALUES (?,?)", (role, mode))
    for record in data["projects"]:
        row = _project(record)
        if row and project_store.get_project(conn, row["projectId"]) is None:
            project_store.create_project(conn, row["name"], row["workspacePath"], project_id=row["projectId"],
                                         repo_branch=row["repoBranch"])
            if row["archived"]:
                conn.execute("UPDATE projects SET archived=1 WHERE project_id=?", (row["projectId"],))


def seed(conn, database_path, profile_path, *, legacy_root=None):
    """Seed at most once per ledger. Invalid profiles are neither replaced nor marked seeded."""
    conn.execute("CREATE TABLE IF NOT EXISTS workbench_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    if conn.execute("SELECT 1 FROM workbench_meta WHERE key='profile_seeded' AND value='1'").fetchone():
        return
    current = _collect(conn)
    has_local = any(current[key] for key in ("roleModels", "hostModes", "projects"))
    legacy_untrusted = False
    try:
        data = read(profile_path)
    except FileNotFoundError:
        data = current
        if not has_local:
            try:
                data = _legacy(legacy_root / database_path.name if legacy_root else database_path)
            except PermissionError:
                legacy_untrusted = True
        _write(profile_path, data)
    with project_store._write_tx(conn):
        if not has_local:
            _import(conn, data)
        conn.execute("INSERT OR REPLACE INTO workbench_meta VALUES ('profile_seeded','1')")
    return "legacy_untrusted" if legacy_untrusted else "seeded"


def synchronize(conn, path):
    if conn.execute("SELECT 1 FROM workbench_meta WHERE key='profile_seeded' AND value='1'").fetchone():
        _write(path, _collect(conn))

