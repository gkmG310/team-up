"""Project CRUD and archive mixin extracted from the canonical store."""
from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any
import uuid

from trisession.dispatch_spec import normalize_exclusive_path


class StoreProjectsMixin:
    # ── Projects ───────────────────────────────────────────────────────────────

    def _project_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        from .store import _json_loads
        mounts = _json_loads(row["readonly_mounts_json"], [])
        return {
            "project_id": row["project_id"],
            "id": row["project_id"],
            "name": row["name"],
            "workspace_path": row["workspace_path"],
            "repo_branch": row["repo_branch"],
            "readonlyMounts": mounts,
            "archived": bool(row["archived"]),
            "deleted": bool(row["deleted"]) if "deleted" in row.keys() else False,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_projects(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        with self._read() as conn:
            sql = "SELECT * FROM projects"
            if not include_archived:
                sql += " WHERE deleted = 0 AND archived = 0"
            else:
                sql += " WHERE deleted = 0"
            sql += " ORDER BY updated_at DESC, created_at DESC"
            return [self._project_dict(r) for r in conn.execute(sql).fetchall()]

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            return self._project_dict(row) if row else None

    def create_project(
        self,
        *,
        name: str,
        workspace_path: str,
        repo_branch: str = "main",
        project_id: str = "",
        readonly_mounts: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        from .store import StoreError, _json_dumps, utcnow
        clean_name = str(name or "").strip()
        clean_ws = str(workspace_path or "").strip()
        if not clean_name:
            raise StoreError("project_name_required", "项目名称不能为空")
        if not clean_ws or not Path(clean_ws).is_absolute():
            raise StoreError("project_repo_invalid", "项目路径必须是绝对路径")
        pid = str(project_id or "").strip() or f"proj-{uuid.uuid4().hex[:12]}"
        mounts = self._normalize_mounts(readonly_mounts or [])
        now = utcnow()
        with self._tx() as (conn, pending):
            existing = conn.execute("SELECT project_id FROM projects WHERE project_id = ?", (pid,)).fetchone()
            if existing:
                raise StoreError("project_already_exists", f"项目已存在: {pid}", status=409)
            conn.execute(
                "INSERT INTO projects(project_id, name, workspace_path, repo_branch, readonly_mounts_json, archived, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
                (pid, clean_name, clean_ws, str(repo_branch or "main").strip() or "main", _json_dumps(mounts), now, now),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=pid, text=f"创建项目 {clean_name}")
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (pid,)).fetchone()
            return self._project_dict(row)

    def rename_project(self, project_id: str, name: str) -> dict[str, Any]:
        from .store import StoreError, utcnow
        clean_name = str(name or "").strip()
        if not clean_name:
            raise StoreError("project_name_required", "项目名称不能为空")
        with self._tx() as (conn, pending):
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row or row["deleted"]:
                raise StoreError("project_not_found", "项目不存在", status=404)
            conn.execute(
                "UPDATE projects SET name = ?, updated_at = ? WHERE project_id = ?",
                (clean_name, utcnow(), project_id),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=project_id, text=f"重命名项目 {clean_name}")
            return self._project_dict(conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone())

    def archive_project(self, project_id: str) -> dict[str, Any]:
        from .store import StoreError, utcnow
        if project_id == "proj-default":
            raise StoreError("cannot_archive_default_project", "默认项目不可归档", status=409)
        with self._tx() as (conn, pending):
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row or row["deleted"]:
                raise StoreError("project_not_found", "项目不存在", status=404)
            if row["archived"]:
                return self._project_dict(row)
            active = conn.execute(
                "SELECT task_ref FROM runs WHERE project_id = ? AND status IN ('pending_approval', 'running', 'ready_to_accept') AND deleted = 0",
                (project_id,),
            ).fetchone()
            if active:
                raise StoreError(
                    "project_has_active_tasks",
                    f"项目仍有进行中任务，暂不可归档: {active['task_ref']}",
                    status=409,
                )
            conn.execute(
                "UPDATE projects SET archived = 1, updated_at = ? WHERE project_id = ?",
                (utcnow(), project_id),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=project_id, text="已归档项目文件夹")
            return self._project_dict(conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone())

    def unarchive_project(self, project_id: str) -> dict[str, Any]:
        from .store import StoreError, utcnow
        with self._tx() as (conn, pending):
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row or row["deleted"]:
                raise StoreError("project_not_found", "项目不存在", status=404)
            if not row["archived"]:
                return self._project_dict(row)
            conn.execute(
                "UPDATE projects SET archived = 0, updated_at = ? WHERE project_id = ?",
                (utcnow(), project_id),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=project_id, text="已恢复项目文件夹")
            return self._project_dict(conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone())

    def delete_project(self, project_id: str) -> dict[str, Any]:
        from .store import StoreError, utcnow
        if project_id == "proj-default":
            raise StoreError("cannot_delete_default_project", "默认项目不可删除", status=409)
        with self._tx() as (conn, pending):
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row or row["deleted"]:
                raise StoreError("project_not_found", "项目不存在", status=404)
            active = conn.execute(
                "SELECT task_ref FROM runs WHERE project_id = ? AND status IN ('pending_approval', 'running', 'ready_to_accept') AND deleted = 0",
                (project_id,),
            ).fetchone()
            if active:
                raise StoreError("project_has_active_tasks", f"项目仍有进行中任务: {active['task_ref']}", status=409)
            conn.execute(
                "UPDATE projects SET deleted = 1, archived = 1, updated_at = ? WHERE project_id = ?",
                (utcnow(), project_id),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=project_id, text="已删除项目文件夹")
            return self._project_dict(conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone())

    def set_project_readonly_mounts(self, project_id: str, mounts: list[dict[str, str]]) -> list[dict[str, str]]:
        from .store import StoreError, _json_dumps, utcnow
        cleaned = self._normalize_mounts(mounts)
        with self._tx() as (conn, pending):
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row or row["deleted"]:
                raise StoreError("project_not_found", "项目不存在", status=404)
            conn.execute(
                "UPDATE projects SET readonly_mounts_json = ?, updated_at = ? WHERE project_id = ?",
                (_json_dumps(cleaned), utcnow(), project_id),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=project_id, text="更新只读依赖目录配置")
        return cleaned

    @staticmethod
    def _normalize_mounts(raw_mounts: list[Any]) -> list[dict[str, str]]:
        from .store import StoreError
        out: list[dict[str, str]] = []
        seen_targets: set[str] = set()
        for item in raw_mounts:
            if isinstance(item, str):
                target = source = item.strip()
            elif isinstance(item, dict):
                target = str(item.get("target") or "").strip()
                source = str(item.get("source") or target).strip()
            else:
                raise StoreError("invalid_readonly_mounts", "无效的挂载配置")
            if not target or not source:
                raise StoreError("invalid_readonly_mounts", "挂载目标和源路径不能为空")
            try:
                norm_t = normalize_exclusive_path(target.replace("\\", "/"))
            except ValueError as exc:
                raise StoreError("invalid_readonly_mounts", f"无效的挂载目标: {target}") from exc
            if norm_t.casefold() in seen_targets:
                raise StoreError("invalid_readonly_mounts", f"重复挂载目标: {norm_t}")
            seen_targets.add(norm_t.casefold())
            out.append({"target": norm_t, "source": source})
        return out
