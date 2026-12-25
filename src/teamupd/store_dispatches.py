"""Dispatch lifecycle, claiming, drain, and orphan recovery mixin extracted from the canonical store."""
from __future__ import annotations

from contextlib import nullcontext
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterable
import uuid

from .artifacts import normalize_artifact_type
from .docker_verify import REMOTE_ISOLATED_VERIFY_ROLES


DEFAULT_PER_ROLE_CONCURRENCY = 4


class StoreDispatchesMixin:
    # ── Dispatch lifecycle (Single-Transaction State Machine) ──────────────────

    def _card_inherits_isolated_verify_conn(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        task: sqlite3.Row,
        *,
        task_by_id: dict[str, sqlite3.Row],
    ) -> bool:
        from .store import _json_loads
        if not REMOTE_ISOLATED_VERIFY_ROLES:
            return False
        iso_roles = tuple(sorted(REMOTE_ISOLATED_VERIFY_ROLES))
        placeholders = ",".join("?" for _ in iso_roles)
        deps = _json_loads(task["depends_on_json"], [])
        upstream_cids: set[str] = set()
        stack_deps = list(deps)
        while stack_deps:
            d_cid = str(stack_deps.pop())
            if d_cid in upstream_cids:
                continue
            upstream_cids.add(d_cid)
            t_row = task_by_id.get(d_cid)
            if t_row is not None:
                stack_deps.extend(_json_loads(t_row["depends_on_json"], []))
        if upstream_cids:
            up_list = tuple(sorted(upstream_cids))
            up_ph = ",".join("?" for _ in up_list)
            hit_up = conn.execute(
                f"SELECT 1 FROM dispatches WHERE run_id = ? AND card_id IN ({up_ph}) "
                f"AND role IN ({placeholders}) AND (status = 'passed' OR COALESCE(commit_sha, '') != '') LIMIT 1",
                (run_id, *up_list, *iso_roles),
            ).fetchone()
            if hit_up is not None:
                return True
        hit_self = conn.execute(
            f"SELECT 1 FROM dispatches WHERE run_id = ? AND card_id = ? "
            f"AND role IN ({placeholders}) AND (COALESCE(commit_sha, '') != '' OR COALESCE(worktree_path, '') != '') LIMIT 1",
            (run_id, task["card_id"], *iso_roles),
        ).fetchone()
        return hit_self is not None

    def list_claimable_ready_candidates(
        self,
        *,
        available_roles: set[str],
        per_role_concurrency: int = DEFAULT_PER_ROLE_CONCURRENCY,
        max_concurrency: int | None = None,
        extra_active_dispatches: dict[str, str] | None = None,
        exclude_artifact_types: Any = None,
        per_project_concurrency: int | None = None,
        max_active_projects: int | None = None,
        exclude_global_cap_roles: set[str] | frozenset[str] | None = None,
        skip_card_keys: set[tuple[str, str]] | frozenset[tuple[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        """Read-only queue-ordered list of claimable ready candidates for pre-claim admission probing."""
        from .store import _active_roles, _json_loads
        if not available_roles:
            return []
        excluded_global = {
            str(item).strip().lower()
            for item in (exclude_global_cap_roles or ())
            if str(item or "").strip()
        }
        excluded_artifacts = {
            normalize_artifact_type(a)
            for a in (exclude_artifact_types or ())
            if str(a or "").strip()
        }
        proj_cap = max(1, int(per_project_concurrency)) if per_project_concurrency is not None else None
        active_proj_cap = max(1, int(max_active_projects)) if max_active_projects is not None else None
        skip_keys = {(str(rid), str(cid)) for (rid, cid) in (skip_card_keys or ())}
        with self._read() as conn:
            active_rows = conn.execute(
                "SELECT d.dispatch_id, d.role, d.status, d.reason_code, d.proc_meta_json, d.pid, d.pgid, "
                "r.project_id "
                "FROM dispatches d "
                "JOIN runs r ON r.run_id = d.run_id "
                "WHERE d.status IN ('running','verifying') "
                f"   OR (d.status IN ('cancelled','failed') AND {self._drain_held_sql_predicate('d.')})"
            ).fetchall()
            counted_ids: set[str] = set()
            global_counted_ids: set[str] = set()
            role_active_counts: dict[str, int] = {}
            role_proj_counts: dict[str, dict[str, int]] = {}
            for r in active_rows:
                did = str(r["dispatch_id"])
                if did in counted_ids:
                    continue
                if r["status"] in ("cancelled", "failed") and not self._is_dispatch_drain_held(r):
                    continue
                counted_ids.add(did)
                role = str(r["role"])
                if role.strip().lower() not in excluded_global:
                    global_counted_ids.add(did)
                role_active_counts[role] = role_active_counts.get(role, 0) + 1
                proj_id = str(r["project_id"] or "")
                if proj_id:
                    by_proj = role_proj_counts.setdefault(role, {})
                    by_proj[proj_id] = by_proj.get(proj_id, 0) + 1
            for did_raw, role_raw in (extra_active_dispatches or {}).items():
                did = str(did_raw)
                role = str(role_raw)
                if not did or not role or did in counted_ids:
                    continue
                counted_ids.add(did)
                if role.strip().lower() not in excluded_global:
                    global_counted_ids.add(did)
                role_active_counts[role] = role_active_counts.get(role, 0) + 1
                if proj_cap is not None or active_proj_cap is not None:
                    extra_proj_row = conn.execute(
                        "SELECT r.project_id FROM dispatches d JOIN runs r ON r.run_id = d.run_id "
                        "WHERE d.dispatch_id = ?",
                        (did,),
                    ).fetchone()
                    if extra_proj_row and extra_proj_row["project_id"]:
                        proj_id = str(extra_proj_row["project_id"])
                        by_proj = role_proj_counts.setdefault(role, {})
                        by_proj[proj_id] = by_proj.get(proj_id, 0) + 1

            if max_concurrency is not None and len(global_counted_ids) >= max(1, int(max_concurrency)):
                return []
            role_limit = max(1, int(per_role_concurrency))
            free_roles = {
                r for r in available_roles
                if role_active_counts.get(r, 0) < role_limit
            }
            if not free_roles:
                return []

            def _role_allowed_for_project(role_name: str, project_id: str) -> bool:
                by_proj = role_proj_counts.get(role_name) or {}
                cur_in_proj = int(by_proj.get(project_id, 0) or 0)
                if proj_cap is not None and cur_in_proj >= proj_cap:
                    return False
                if active_proj_cap is not None and cur_in_proj <= 0:
                    active_proj_num = sum(1 for cnt in by_proj.values() if int(cnt or 0) > 0)
                    if active_proj_num >= active_proj_cap:
                        return False
                return True

            running_runs = list(conn.execute(
                "SELECT * FROM runs WHERE status = 'running' AND deleted = 0 ORDER BY created_at ASC, rowid ASC"
            ).fetchall())
            if (proj_cap is not None or active_proj_cap is not None) and len(available_roles) == 1:
                sole_role = next(iter(available_roles))
                sole_by_proj = role_proj_counts.get(sole_role) or {}
                running_runs.sort(
                    key=lambda r: (
                        int(sole_by_proj.get(str(r["project_id"]), 0) or 0),
                        str(r["created_at"]),
                    )
                )

            out: list[dict[str, Any]] = []
            for run in running_runs:
                run_artifact_type = normalize_artifact_type(
                    run["artifact_type"] if "artifact_type" in run.keys() else "code"
                )
                if excluded_artifacts and run_artifact_type in excluded_artifacts:
                    continue
                run_project_id = str(run["project_id"] or "")
                if (proj_cap is not None or active_proj_cap is not None) and not any(
                    _role_allowed_for_project(r, run_project_id) for r in free_roles
                ):
                    continue
                run_id = run["run_id"]
                all_tasks = conn.execute(
                    "SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run_id,)
                ).fetchall()
                status_by_id = {t["card_id"]: t["status"] for t in all_tasks}
                task_by_id = {t["card_id"]: t for t in all_tasks}
                run_held_rows = conn.execute(
                    "SELECT card_id, status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
                    f"WHERE run_id = ? AND {self._drain_held_sql_predicate()}",
                    (run_id,),
                ).fetchall()
                held_card_ids = {str(hr["card_id"]) for hr in run_held_rows if self._is_dispatch_drain_held(hr)}

                for task in all_tasks:
                    if task["status"] != "queued":
                        continue
                    task_cid = str(task["card_id"])
                    if skip_keys and (str(run_id), task_cid) in skip_keys:
                        continue
                    pending_decs_for_card, _ = self._decisions_state_conn(
                        conn, run, card_id=task_cid,
                    )
                    if pending_decs_for_card:
                        continue
                    if held_card_ids:
                        dep_cids = {str(dr["card_id"]) for dr in self._collect_transitive_dependents(all_tasks, {task_cid})}
                        if task_cid in held_card_ids or (dep_cids & held_card_ids):
                            continue
                    deps = _json_loads(task["depends_on_json"], [])
                    if any(status_by_id.get(d) != "passed" for d in deps):
                        continue
                    eligible = _json_loads(task["eligible_roles_json"], list(_active_roles()))
                    excluded = set(_json_loads(task["excluded_roles_json"], []))
                    candidates = [
                        r for r in eligible
                        if r in free_roles
                        and r not in excluded
                        and _role_allowed_for_project(r, run_project_id)
                    ]
                    if not candidates:
                        continue
                    failed_roles = {
                        d["role"]
                        for d in conn.execute(
                            "SELECT role FROM dispatches WHERE run_id = ? AND card_id = ? "
                            "AND status = 'failed' AND COALESCE(reason_code, '') != 'headless_runner_interrupted'",
                            (run_id, task["card_id"]),
                        ).fetchall()
                    }
                    fresh_candidates = [r for r in candidates if r not in failed_roles]
                    if fresh_candidates:
                        pool_candidates = fresh_candidates
                    else:
                        has_busy_fresh = any(
                            r in available_roles and r not in excluded and r not in failed_roles
                            for r in eligible
                        )
                        if has_busy_fresh:
                            continue
                        pool_candidates = candidates
                    inherited_isolated = (
                        run_artifact_type == "code"
                        and self._card_inherits_isolated_verify_conn(conn, run_id, task, task_by_id=task_by_id)
                    )
                    if run_artifact_type == "code":
                        isolated_roles = [
                            r for r in pool_candidates
                            if (r in REMOTE_ISOLATED_VERIFY_ROLES) or inherited_isolated
                        ]
                        non_isolated_roles = [
                            r for r in pool_candidates
                            if not ((r in REMOTE_ISOLATED_VERIFY_ROLES) or inherited_isolated)
                        ]
                    else:
                        isolated_roles = []
                        non_isolated_roles = list(pool_candidates)
                    out.append({
                        "runId": str(run_id),
                        "cardId": task_cid,
                        "artifactType": run_artifact_type,
                        "verifyCommands": _json_loads(task["verify_commands_json"], []),
                        "isolatedRoles": isolated_roles,
                        "nonIsolatedRoles": non_isolated_roles,
                        "inheritedIsolated": bool(inherited_isolated),
                    })
            return out

    def claim_next_dispatch(
        self,
        *,
        available_roles: set[str],
        role_priority: Callable[[str], tuple[Any, ...]] | None = None,
        incarnation_id: str = "",
        tx_fence: Callable[[], Any] | None = None,
        per_role_concurrency: int = DEFAULT_PER_ROLE_CONCURRENCY,
        max_concurrency: int | None = None,
        extra_active_dispatches: dict[str, str] | None = None,
        exclude_artifact_types: Any = None,
        per_project_concurrency: int | None = None,
        max_active_projects: int | None = None,
        exclude_global_cap_roles: set[str] | frozenset[str] | None = None,
        card_filter: Callable[[sqlite3.Row, sqlite3.Row], bool] | None = None,
        isolated_verify_filter: Callable[[sqlite3.Row, sqlite3.Row], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Atomically pick one ready DAG task and the least-active eligible role."""
        from .store import utcnow
        now = utcnow()
        excluded_global = {
            str(item).strip().lower()
            for item in (exclude_global_cap_roles or ())
            if str(item or "").strip()
        }
        with self._tx() as (conn, pending):
            with (tx_fence() if tx_fence is not None else nullcontext(True)) as fence_ok:
                if not fence_ok:
                    return None
                active_rows = conn.execute(
                    "SELECT d.dispatch_id, d.role, d.status, d.reason_code, d.proc_meta_json, d.pid, d.pgid, "
                    "r.project_id "
                    "FROM dispatches d "
                    "JOIN runs r ON r.run_id = d.run_id "
                    "WHERE d.status IN ('running','verifying') "
                    f"   OR (d.status IN ('cancelled','failed') AND {self._drain_held_sql_predicate('d.')})"
                ).fetchall()
                counted_ids: set[str] = set()
                global_counted_ids: set[str] = set()
                role_active_counts: dict[str, int] = {}
                role_project_active_counts: dict[str, dict[str, int]] = {}
                for r in active_rows:
                    did = str(r["dispatch_id"])
                    if did in counted_ids:
                        continue
                    if r["status"] in ("cancelled", "failed") and not self._is_dispatch_drain_held(r):
                        continue
                    counted_ids.add(did)
                    role = str(r["role"])
                    if role.strip().lower() not in excluded_global:
                        global_counted_ids.add(did)
                    role_active_counts[role] = role_active_counts.get(role, 0) + 1
                    proj_id = str(r["project_id"] or "")
                    if proj_id:
                        by_proj = role_project_active_counts.setdefault(role, {})
                        by_proj[proj_id] = by_proj.get(proj_id, 0) + 1
                for did_raw, role_raw in (extra_active_dispatches or {}).items():
                    did = str(did_raw)
                    role = str(role_raw)
                    if not did or not role or did in counted_ids:
                        continue
                    counted_ids.add(did)
                    if role.strip().lower() not in excluded_global:
                        global_counted_ids.add(did)
                    role_active_counts[role] = role_active_counts.get(role, 0) + 1
                    if per_project_concurrency is not None or max_active_projects is not None:
                        extra_proj_row = conn.execute(
                            "SELECT r.project_id FROM dispatches d JOIN runs r ON r.run_id = d.run_id "
                            "WHERE d.dispatch_id = ?",
                            (did,),
                        ).fetchone()
                        if extra_proj_row and extra_proj_row["project_id"]:
                            proj_id = str(extra_proj_row["project_id"])
                            by_proj = role_project_active_counts.setdefault(role, {})
                            by_proj[proj_id] = by_proj.get(proj_id, 0) + 1
                if max_concurrency is not None and len(global_counted_ids) >= max(1, int(max_concurrency)):
                    return None
                role_limit = max(1, int(per_role_concurrency))
                free_roles = {
                    r for r in available_roles
                    if role_active_counts.get(r, 0) < role_limit
                }
                if not free_roles:
                    return None
                return self._claim_next_dispatch_locked(
                    conn,
                    pending,
                    now=now,
                    available_roles=available_roles,
                    free_roles=free_roles,
                    role_active_counts=role_active_counts,
                    role_priority=role_priority,
                    incarnation_id=incarnation_id,
                    exclude_artifact_types=exclude_artifact_types,
                    role_project_active_counts=role_project_active_counts,
                    per_project_concurrency=per_project_concurrency,
                    max_active_projects=max_active_projects,
                    card_filter=card_filter,
                    isolated_verify_filter=isolated_verify_filter,
                )

    def _claim_next_dispatch_locked(
        self,
        conn: sqlite3.Connection,
        pending: list[dict[str, Any]],
        *,
        now: str,
        available_roles: set[str],
        free_roles: set[str],
        role_active_counts: dict[str, int],
        role_priority: Callable[[str], tuple[Any, ...]] | None,
        incarnation_id: str,
        exclude_artifact_types: Any = None,
        role_project_active_counts: dict[str, dict[str, int]] | None = None,
        per_project_concurrency: int | None = None,
        max_active_projects: int | None = None,
        card_filter: Callable[[sqlite3.Row, sqlite3.Row], bool] | None = None,
        isolated_verify_filter: Callable[[sqlite3.Row, sqlite3.Row], bool] | None = None,
    ) -> dict[str, Any] | None:
            from .store import _active_roles, _json_loads
            excluded_artifacts = {
                normalize_artifact_type(a) for a in (exclude_artifact_types or ()) if str(a or "").strip()
            }
            role_proj_counts = role_project_active_counts or {}
            proj_cap = max(1, int(per_project_concurrency)) if per_project_concurrency is not None else None
            active_proj_cap = max(1, int(max_active_projects)) if max_active_projects is not None else None

            def _role_allowed_for_project(role_name: str, project_id: str) -> bool:
                by_proj = role_proj_counts.get(role_name) or {}
                cur_in_proj = int(by_proj.get(project_id, 0) or 0)
                if proj_cap is not None and cur_in_proj >= proj_cap:
                    return False
                if active_proj_cap is not None and cur_in_proj <= 0:
                    active_proj_num = sum(1 for cnt in by_proj.values() if int(cnt or 0) > 0)
                    if active_proj_num >= active_proj_cap:
                        return False
                return True

            running_runs = list(conn.execute(
                "SELECT * FROM runs WHERE status = 'running' AND deleted = 0 ORDER BY created_at ASC, rowid ASC"
            ).fetchall())
            if (proj_cap is not None or active_proj_cap is not None) and len(available_roles) == 1:
                sole_role = next(iter(available_roles))
                sole_by_proj = role_proj_counts.get(sole_role) or {}
                running_runs.sort(
                    key=lambda r: (
                        int(sole_by_proj.get(str(r["project_id"]), 0) or 0),
                        str(r["created_at"]),
                    )
                )
            for run in running_runs:
                run_artifact_type = normalize_artifact_type(
                    run["artifact_type"] if "artifact_type" in run.keys() else "code"
                )
                if excluded_artifacts and run_artifact_type in excluded_artifacts:
                    continue
                run_project_id = str(run["project_id"] or "")
                if (proj_cap is not None or active_proj_cap is not None) and not any(
                    _role_allowed_for_project(r, run_project_id) for r in free_roles
                ):
                    continue
                run_id = run["run_id"]
                all_tasks = conn.execute(
                    "SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run_id,)
                ).fetchall()
                status_by_id = {t["card_id"]: t["status"] for t in all_tasks}
                task_by_id = {t["card_id"]: t for t in all_tasks}

                def _upstream_commits(card_deps: list[str]) -> list[str]:
                    ordered: list[str] = []
                    visited: set[str] = set()
                    def _dfs(cid: str) -> None:
                        if cid in visited:
                            return
                        visited.add(cid)
                        t_row = task_by_id.get(cid)
                        if not t_row:
                            return
                        for parent in _json_loads(t_row["depends_on_json"], []):
                            _dfs(parent)
                        sha = str(t_row["commit_sha"] or "").strip()
                        if sha and sha not in ordered:
                            ordered.append(sha)
                    for d in card_deps:
                        _dfs(d)
                    return ordered

                run_held_rows = conn.execute(
                    "SELECT card_id, status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
                    f"WHERE run_id = ? AND {self._drain_held_sql_predicate()}",
                    (run_id,),
                ).fetchall()
                held_card_ids = {str(hr["card_id"]) for hr in run_held_rows if self._is_dispatch_drain_held(hr)}

                for task in all_tasks:
                    if task["status"] != "queued":
                        continue
                    pending_decs_for_card, confirmed_decs_for_card = self._decisions_state_conn(
                        conn, run, card_id=str(task["card_id"]),
                    )
                    if pending_decs_for_card:
                        continue
                    if held_card_ids:
                        task_cid = str(task["card_id"])
                        dep_cids = {str(dr["card_id"]) for dr in self._collect_transitive_dependents(all_tasks, {task_cid})}
                        if task_cid in held_card_ids or (dep_cids & held_card_ids):
                            continue
                    deps = _json_loads(task["depends_on_json"], [])
                    if any(status_by_id.get(d) != "passed" for d in deps):
                        continue
                    eligible = _json_loads(task["eligible_roles_json"], list(_active_roles()))
                    excluded = set(_json_loads(task["excluded_roles_json"], []))
                    candidates = [
                        r for r in eligible
                        if r in free_roles
                        and r not in excluded
                        and _role_allowed_for_project(r, run_project_id)
                    ]
                    if not candidates:
                        continue
                    if card_filter is not None and not card_filter(run, task):
                        continue
                    run_atype = run_artifact_type
                    inherited_isolated = (
                        run_atype == "code"
                        and self._card_inherits_isolated_verify_conn(conn, run_id, task, task_by_id=task_by_id)
                    )
                    isolation_blocked_roles: set[str] = set()
                    if (
                        isolated_verify_filter is not None
                        and run_atype == "code"
                        and any((r in REMOTE_ISOLATED_VERIFY_ROLES) or inherited_isolated for r in candidates)
                    ):
                        if not isolated_verify_filter(run, task):
                            isolation_blocked_roles = {
                                r for r in candidates
                                if (r in REMOTE_ISOLATED_VERIFY_ROLES) or inherited_isolated
                            }
                            candidates = [
                                r for r in candidates
                                if r not in isolation_blocked_roles
                            ]
                            if not candidates:
                                continue

                    # Role rotation: strongly prefer roles that haven't failed on this card yet.
                    # If fresh eligible roles exist in available_roles (just currently busy), wait instead of
                    # immediately re-feeding the card back to the role that just failed on it.
                    failed_roles = {
                        d["role"]
                        for d in conn.execute(
                            "SELECT role FROM dispatches WHERE run_id = ? AND card_id = ? "
                            "AND status = 'failed' AND COALESCE(reason_code, '') != 'headless_runner_interrupted'",
                            (run_id, task["card_id"]),
                        ).fetchall()
                    }
                    fresh_candidates = [r for r in candidates if r not in failed_roles]
                    if fresh_candidates:
                        pool = fresh_candidates
                    else:
                        has_busy_fresh = any(
                            r in available_roles
                            and r not in excluded
                            and r not in failed_roles
                            and r not in isolation_blocked_roles
                            for r in eligible
                        )
                        if has_busy_fresh:
                            continue
                        pool = candidates
                    if role_priority:
                        pool.sort(key=lambda r: (role_active_counts.get(r, 0), role_priority(r)))
                    else:
                        pool.sort(key=lambda r: role_active_counts.get(r, 0))
                    chosen_role = pool[0]

                    next_attempt = int(task["attempt"]) + 1
                    dispatch_id = f"dsp-{uuid.uuid4().hex[:16]}"
                    branch_name = f"teamup/{run['task_ref'].lower()}/{task['card_id']}/a{next_attempt}-{dispatch_id[-6:]}"

                    conn.execute(
                        "INSERT INTO dispatches(dispatch_id, run_id, card_id, attempt, kind, role, "
                        "model_override, effort_override, branch_name, incarnation_id, status, started_at) "
                        "VALUES (?, ?, ?, ?, 'worker', ?, ?, ?, ?, ?, 'running', ?)",
                        (
                            dispatch_id, run_id, task["card_id"], next_attempt, chosen_role,
                            _json_loads(task["model_overrides_json"], {}).get(chosen_role),
                            _json_loads(task["effort_overrides_json"], {}).get(chosen_role),
                            branch_name, incarnation_id, now,
                        ),
                    )
                    conn.execute(
                        "UPDATE tasks SET status = 'running', assigned_role = ?, attempt = ?, "
                        "active_dispatch_id = ?, branch_name = ?, reason_code = NULL, reason_zh = NULL, "
                        "started_at = COALESCE(started_at, ?), ended_at = NULL, updated_at = ? "
                        "WHERE run_id = ? AND card_id = ?",
                        (chosen_role, next_attempt, dispatch_id, branch_name, now, now, run_id, task["card_id"]),
                    )
                    conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (now, run_id))
                    proj = conn.execute("SELECT * FROM projects WHERE project_id = ?", (run["project_id"],)).fetchone()
                    self._append_event(
                        conn, pending,
                        kind="worker_claimed", project_id=run["project_id"], task_ref=run["task_ref"],
                        sender_role=chosen_role,
                        text=f"{chosen_role} 开始执行 {task['card_id']} (Attempt {next_attempt})",
                        meta={"cardId": task["card_id"], "dispatchId": dispatch_id, "attempt": next_attempt},
                    )
                    # Settle any queued @mentions whose target role lost its chance on this card and has no other eligible queued/active cards!
                    self._settle_unreachable_queued_mentions_conn(
                        conn, pending, run_id, run["task_ref"], now=now, reason_override="role_not_selected_for_card",
                    )
                    isolated_verify_required = (
                        (chosen_role in REMOTE_ISOLATED_VERIFY_ROLES)
                        or inherited_isolated
                    )
                    return {
                        "dispatchId": dispatch_id,
                        "runId": run_id,
                        "taskRef": run["task_ref"],
                        "projectId": run["project_id"],
                        "project": self._project_dict(proj),
                        "runTitle": run["title"],
                        "runScope": run["scope"],
                        "leadRole": run["lead_role"],
                        "baseCommit": run["base_commit"],
                        "artifactType": normalize_artifact_type(run["artifact_type"] if "artifact_type" in run.keys() else "code"),
                        "artifactSpec": _json_loads(run["artifact_spec_json"], {}) if "artifact_spec_json" in run.keys() else {},
                        "issueVersion": int(run["issue_version"] or 1) if "issue_version" in run.keys() else 1,
                        "confirmedDecisions": confirmed_decs_for_card,
                        "cardId": task["card_id"],
                        "cardTitle": task["title"],
                        "cardSummary": task["summary"],
                        "paths": _json_loads(task["paths_json"], []),
                        "dependsOn": deps,
                        "upstreamCommits": _upstream_commits(deps),
                        "verifyCommands": _json_loads(task["verify_commands_json"], []),
                        "verifyPythonPath": _json_loads(task["verify_python_path_json"], []),
                        "timeoutSeconds": int(task["timeout_seconds"]),
                        "maxAttempts": int(task["max_attempts"]),
                        "eligibleRoles": _json_loads(task["eligible_roles_json"], []),
                        "attempt": next_attempt,
                        "role": chosen_role,
                        "branchName": branch_name,
                        "modelOverride": _json_loads(task["model_overrides_json"], {}).get(chosen_role),
                        "effortOverride": _json_loads(task["effort_overrides_json"], {}).get(chosen_role),
                        "reviewFeedback": str(task["review_feedback"] or ""),
                        "isolatedVerifyRequired": isolated_verify_required,
                    }
            return None

    def mark_dispatch_runtime(
        self,
        dispatch_id: str,
        *,
        worktree_path: str = "",
        pid: int | None = None,
        pgid: int | None = None,
        proc_meta: dict[str, Any] | None = None,
        clear_pid: bool = False,
        status: str = "",
    ) -> None:
        from .store import StoreError, _json_dumps, _json_loads, reason_label, utcnow
        now = utcnow()
        with self._tx() as (conn, _):
            row = conn.execute(
                "SELECT run_id, card_id, status, pid, pgid, reason_code, proc_meta_json "
                "FROM dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
            if not row or row["status"] == "passed":
                return
            incoming_meta = proc_meta if isinstance(proc_meta, dict) else {}
            incoming_state = str(incoming_meta.get("state") or "")
            existing_meta = _json_loads(row["proc_meta_json"], {})
            if not isinstance(existing_meta, dict):
                existing_meta = {}
            existing_held = self._is_dispatch_drain_held(row)
            incoming_hold = (
                incoming_state == "cleanup_pending"
                or incoming_meta.get("drainHeld") is True
                or incoming_meta.get("procDrainUnverified") is True
                or incoming_meta.get("identityConflict") is True
            )
            if row["status"] == "failed":
                if incoming_hold and not self._is_dispatch_confirmed_drained(row):
                    _, zh_held = reason_label("orphan_process_drain_unverified")
                    same_gen = self._identity_matches_for_merge(existing_meta, incoming_meta)
                    sql_json_conflict = self._has_sql_json_proc_conflict(existing_meta, pid=row["pid"], pgid=row["pgid"])
                    incoming_proc_conflict = (
                        self._has_sql_json_proc_conflict(incoming_meta, pid=row["pid"], pgid=row["pgid"])
                        or self._has_sql_json_proc_conflict(existing_meta, pid=pid, pgid=pgid)
                    )
                    if sql_json_conflict or incoming_proc_conflict:
                        merged_meta = self._merge_hold_meta(existing_meta, {})
                        merged_meta["identityConflict"] = True
                        if incoming_meta.get("procDrainUnverified") is True:
                            merged_meta["procDrainUnverified"] = True
                        if incoming_state == "cleanup_pending":
                            merged_meta["state"] = "cleanup_pending"
                        conn.execute(
                            "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                            ("orphan_process_drain_unverified", zh_held, _json_dumps(merged_meta), dispatch_id),
                        )
                        return
                    merged_meta = self._merge_hold_meta(existing_meta, incoming_meta)
                    f_updates = [
                        "reason_code = ?",
                        "reason_zh = ?",
                        "proc_meta_json = ?",
                    ]
                    f_params: list[Any] = [
                        "orphan_process_drain_unverified",
                        zh_held,
                        _json_dumps(merged_meta),
                    ]
                    if worktree_path and same_gen:
                        f_updates.append("worktree_path = ?")
                        f_params.append(worktree_path)
                    if same_gen and not merged_meta.get("identityConflict"):
                        if row["pid"] is None and pid is not None:
                            f_updates.append("pid = ?")
                            f_params.append(int(pid))
                        if row["pgid"] is None and pgid is not None:
                            f_updates.append("pgid = ?")
                            f_params.append(int(pgid))
                    f_params.append(dispatch_id)
                    conn.execute(f"UPDATE dispatches SET {', '.join(f_updates)} WHERE dispatch_id = ?", f_params)
                return
            if row["status"] == "cancelled":
                if incoming_state == "launching":
                    if (
                        not self._is_dispatch_confirmed_drained(row)
                        and (
                            str(existing_meta.get("state") or "") == "cleanup_pending"
                            or existing_meta.get("procDrainUnverified") is True
                            or existing_meta.get("identityConflict") is True
                        )
                    ):
                        raise StoreError(
                            "orphan_process_drain_unverified",
                            "旧执行容器或进程排空未确认，禁止启动新验证或覆盖现场",
                            status=409,
                        )
                    raise StoreError("dispatch_already_cancelled", "执行记录已取消，禁止启动新子进程", status=409)
                if incoming_hold and not self._is_dispatch_confirmed_drained(row):
                    _, zh_held = reason_label("orphan_process_drain_unverified")
                    sql_json_conflict = self._has_sql_json_proc_conflict(existing_meta, pid=row["pid"], pgid=row["pgid"])
                    incoming_proc_conflict = (
                        self._has_sql_json_proc_conflict(incoming_meta, pid=row["pid"], pgid=row["pgid"])
                        or self._has_sql_json_proc_conflict(existing_meta, pid=pid, pgid=pgid)
                    )
                    if sql_json_conflict or incoming_proc_conflict:
                        merged_meta = self._merge_hold_meta(existing_meta, {})
                        merged_meta["identityConflict"] = True
                        if incoming_meta.get("procDrainUnverified") is True:
                            merged_meta["procDrainUnverified"] = True
                        if incoming_state == "cleanup_pending":
                            merged_meta["state"] = "cleanup_pending"
                        conn.execute(
                            "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                            ("orphan_process_drain_unverified", zh_held, _json_dumps(merged_meta), dispatch_id),
                        )
                        return
                    c_updates: list[str] = ["reason_code = ?", "reason_zh = ?"]
                    c_params: list[Any] = ["orphan_process_drain_unverified", zh_held]
                    same_gen = self._identity_matches_for_merge(existing_meta, incoming_meta)
                    merged_meta = self._merge_hold_meta(existing_meta, incoming_meta)
                    if merged_meta.get("state") == "drained":
                        merged_meta["state"] = "running"
                    if existing_meta.get("procDrainUnverified") is True or incoming_meta.get("procDrainUnverified") is True:
                        merged_meta["procDrainUnverified"] = True
                    if worktree_path and (not existing_held or same_gen):
                        c_updates.append("worktree_path = ?")
                        c_params.append(worktree_path)
                    if same_gen and not merged_meta.get("identityConflict"):
                        # Fill missing PID/PGID columns ONLY when execution token & container match.
                        if row["pid"] is None and pid is not None:
                            c_updates.append("pid = ?")
                            c_params.append(int(pid))
                        if row["pgid"] is None and pgid is not None:
                            c_updates.append("pgid = ?")
                            c_params.append(int(pgid))
                    c_updates.append("proc_meta_json = ?")
                    c_params.append(_json_dumps(merged_meta))
                    c_params.append(dispatch_id)
                    conn.execute(f"UPDATE dispatches SET {', '.join(c_updates)} WHERE dispatch_id = ?", c_params)
                    return
                if not existing_held:
                    # prepare_worktree may return after cancellation and even after a new claim.
                    if worktree_path and worktree_path.strip():
                        conn.execute(
                            "UPDATE dispatches SET worktree_path = ? WHERE dispatch_id = ? "
                            "AND status = 'cancelled' AND COALESCE(worktree_path, '') = ''",
                            (worktree_path, dispatch_id),
                        )
                    return
                # Late same-generation runtime registration or drain completion on a cancelled drain-held dispatch:
                # update ONLY this dispatch row (never overwrite `tasks` or any newer attempt!).
                same_gen = self._identity_matches_for_merge(existing_meta, incoming_meta)
                if incoming_state == "drained":
                    if (
                        str(existing_meta.get("state") or "") == "cleanup_pending"
                        or existing_meta.get("procDrainUnverified") is True
                        or existing_meta.get("identityConflict") is True
                    ):
                        # Only authoritative drain_dispatches / recover_orphaned_dispatches may clear these holds.
                        return
                    if not self._identity_matches_for_drain_clear(
                        existing_meta,
                        incoming_meta,
                        existing_pid=row["pid"],
                        existing_pgid=row["pgid"],
                    ):
                        return
                if incoming_state != "drained":
                    sql_json_conflict = self._has_sql_json_proc_conflict(existing_meta, pid=row["pid"], pgid=row["pgid"])
                    incoming_proc_conflict = (
                        self._has_sql_json_proc_conflict(incoming_meta, pid=row["pid"], pgid=row["pgid"])
                        or self._has_sql_json_proc_conflict(existing_meta, pid=pid, pgid=pgid)
                    )
                    if sql_json_conflict or incoming_proc_conflict:
                        merged_meta = self._merge_hold_meta(existing_meta, {})
                        merged_meta["identityConflict"] = True
                        if incoming_meta.get("procDrainUnverified") is True:
                            merged_meta["procDrainUnverified"] = True
                        if incoming_state == "cleanup_pending":
                            merged_meta["state"] = "cleanup_pending"
                        conn.execute(
                            "UPDATE dispatches SET proc_meta_json = ? WHERE dispatch_id = ?",
                            (_json_dumps(merged_meta), dispatch_id),
                        )
                        return
                    # Always freeze held identity monotonically; never overwrite or clear SQL pid/pgid.
                    merged_meta = self._merge_hold_meta(existing_meta, incoming_meta)
                else:
                    merged_meta = {**existing_meta, **incoming_meta}
                    for id_key in ("isolated", "containerName", "runToken"):
                        if id_key in existing_meta and existing_meta.get(id_key) not in (None, ""):
                            merged_meta[id_key] = existing_meta[id_key]
                c_updates = []
                c_params = []
                if worktree_path and same_gen:
                    c_updates.append("worktree_path = ?")
                    c_params.append(worktree_path)
                if incoming_state == "drained":
                    merged_meta["state"] = "drained"
                    merged_meta["drainHeld"] = False
                    merged_meta["procDrainUnverified"] = False
                    merged_meta["identityConflict"] = False
                    c_updates.extend(["pid = NULL", "pgid = NULL", "proc_meta_json = ?"])
                    c_params.append(_json_dumps(merged_meta))
                else:
                    merged_meta["drainHeld"] = True
                    if merged_meta.get("state") == "drained":
                        merged_meta["state"] = "running"
                    if same_gen and not merged_meta.get("identityConflict"):
                        if pid is not None and row["pid"] is None:
                            c_updates.append("pid = ?")
                            c_params.append(int(pid))
                        if pgid is not None and row["pgid"] is None:
                            c_updates.append("pgid = ?")
                            c_params.append(int(pgid))
                    c_updates.append("proc_meta_json = ?")
                    c_params.append(_json_dumps(merged_meta))
                if c_updates:
                    c_params.append(dispatch_id)
                    conn.execute(f"UPDATE dispatches SET {', '.join(c_updates)} WHERE dispatch_id = ?", c_params)
                return
            if existing_held:
                if incoming_state == "launching":
                    raise StoreError(
                        "orphan_process_drain_unverified",
                        "旧执行容器或进程排空未确认，禁止启动新验证或覆盖现场",
                        status=409,
                    )
                if incoming_hold and not self._is_dispatch_confirmed_drained(row):
                    _, zh_held = reason_label("orphan_process_drain_unverified")
                    sql_json_conflict = self._has_sql_json_proc_conflict(existing_meta, pid=row["pid"], pgid=row["pgid"])
                    incoming_proc_conflict = (
                        self._has_sql_json_proc_conflict(incoming_meta, pid=row["pid"], pgid=row["pgid"])
                        or self._has_sql_json_proc_conflict(existing_meta, pid=pid, pgid=pgid)
                    )
                    if sql_json_conflict or incoming_proc_conflict:
                        merged_meta = self._merge_hold_meta(existing_meta, {})
                        merged_meta["identityConflict"] = True
                        if incoming_meta.get("procDrainUnverified") is True:
                            merged_meta["procDrainUnverified"] = True
                        if incoming_state == "cleanup_pending":
                            merged_meta["state"] = "cleanup_pending"
                        conn.execute(
                            "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                            ("orphan_process_drain_unverified", zh_held, _json_dumps(merged_meta), dispatch_id),
                        )
                        return
                    same_gen = self._identity_matches_for_merge(existing_meta, incoming_meta)
                    merged_meta = self._merge_hold_meta(existing_meta, incoming_meta)
                    h_updates = ["reason_code = ?", "reason_zh = ?", "proc_meta_json = ?"]
                    h_params = ["orphan_process_drain_unverified", zh_held, _json_dumps(merged_meta)]
                    if same_gen and not merged_meta.get("identityConflict"):
                        if row["pid"] is None and pid is not None:
                            h_updates.append("pid = ?")
                            h_params.append(int(pid))
                        if row["pgid"] is None and pgid is not None:
                            h_updates.append("pgid = ?")
                            h_params.append(int(pgid))
                    h_params.append(dispatch_id)
                    conn.execute(f"UPDATE dispatches SET {', '.join(h_updates)} WHERE dispatch_id = ?", h_params)
                return
            if incoming_hold:
                _, zh_held = reason_label("orphan_process_drain_unverified")
                sql_json_conflict = self._has_sql_json_proc_conflict(existing_meta, pid=row["pid"], pgid=row["pgid"])
                incoming_proc_conflict = (
                    self._has_sql_json_proc_conflict(incoming_meta, pid=row["pid"], pgid=row["pgid"])
                    or self._has_sql_json_proc_conflict(existing_meta, pid=pid, pgid=pgid)
                )
                if sql_json_conflict or incoming_proc_conflict:
                    merged_meta = self._merge_hold_meta(existing_meta, {})
                    merged_meta["identityConflict"] = True
                    if incoming_meta.get("procDrainUnverified") is True:
                        merged_meta["procDrainUnverified"] = True
                    if incoming_state == "cleanup_pending":
                        merged_meta["state"] = "cleanup_pending"
                    conn.execute(
                        "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                        ("orphan_process_drain_unverified", zh_held, _json_dumps(merged_meta), dispatch_id),
                    )
                    return
                same_gen = self._identity_matches_for_merge(existing_meta, incoming_meta)
                merged_meta = self._merge_hold_meta(existing_meta, incoming_meta)
                h_updates = ["reason_code = ?", "reason_zh = ?", "proc_meta_json = ?"]
                h_params: list[Any] = [
                    "orphan_process_drain_unverified",
                    zh_held,
                    _json_dumps(merged_meta),
                ]
                if worktree_path and same_gen:
                    h_updates.append("worktree_path = ?")
                    h_params.append(worktree_path)
                if same_gen and not merged_meta.get("identityConflict"):
                    if row["pid"] is None and pid is not None:
                        h_updates.append("pid = ?")
                        h_params.append(int(pid))
                    if row["pgid"] is None and pgid is not None:
                        h_updates.append("pgid = ?")
                        h_params.append(int(pgid))
                h_params.append(dispatch_id)
                conn.execute(f"UPDATE dispatches SET {', '.join(h_updates)} WHERE dispatch_id = ?", h_params)
                return
            if incoming_state == "drained":
                if not self._identity_matches_for_drain_clear(
                    existing_meta,
                    incoming_meta,
                    existing_pid=row["pid"],
                    existing_pgid=row["pgid"],
                ):
                    return
                active_drained_meta = {**existing_meta, **incoming_meta}
                for id_key in ("isolated", "containerName", "runToken"):
                    if id_key in existing_meta and existing_meta.get(id_key) not in (None, ""):
                        active_drained_meta[id_key] = existing_meta[id_key]
                active_drained_meta["state"] = "drained"
                active_drained_meta["drainHeld"] = False
                active_drained_meta["procDrainUnverified"] = False
                active_drained_meta["identityConflict"] = False
            updates = []
            params: list[Any] = []
            if worktree_path:
                updates.append("worktree_path = ?")
                params.append(worktree_path)
            if clear_pid:
                updates.append("pid = NULL")
                updates.append("pgid = NULL")
            else:
                if pid is not None:
                    updates.append("pid = ?")
                    params.append(int(pid))
                if pgid is not None:
                    updates.append("pgid = ?")
                    params.append(int(pgid))
            if incoming_state == "drained":
                updates.append("proc_meta_json = ?")
                params.append(_json_dumps(active_drained_meta))
            elif isinstance(proc_meta, dict) and proc_meta:
                updates.append("proc_meta_json = ?")
                params.append(_json_dumps(proc_meta))
            if status in ("running", "verifying"):
                updates.append("status = ?")
                params.append(status)
            if updates:
                params.append(dispatch_id)
                conn.execute(f"UPDATE dispatches SET {', '.join(updates)} WHERE dispatch_id = ?", params)
            t_updates = ["updated_at = ?"]
            t_params: list[Any] = [now]
            if worktree_path:
                t_updates.append("worktree_path = ?")
                t_params.append(worktree_path)
            if status in ("running", "verifying"):
                t_updates.append("status = ?")
                t_params.append(status)
            t_params.extend([row["run_id"], row["card_id"]])
            conn.execute(f"UPDATE tasks SET {', '.join(t_updates)} WHERE run_id = ? AND card_id = ?", t_params)

    def finish_dispatch(
        self,
        dispatch_id: str,
        *,
        passed: bool,
        reason_code: str = "",
        exit_code: int | None = None,
        commit_sha: str = "",
        session_id: str = "",
        actual_model: str = "",
        summary: str = "",
        verify_failure: dict[str, Any] | None = None,
        delivery: dict[str, Any] | None = None,
        stats: dict[str, Any] | None = None,
        is_infra_crash: bool = False,
        proc_meta: dict[str, Any] | None = None,
        _verified_drain_cas: tuple[str, Any, Any, Any] | None = None,
    ) -> dict[str, Any]:
        """Single-transaction settlement of dispatch -> task -> downstream DAG -> run."""
        from .store import (
            MAX_INFRA_RETRIES,
            NON_RETRYABLE_REASONS,
            REMOTE_POLICY_EXCLUDE_ROLE_REASONS,
            StoreError,
            _active_roles,
            _error_detail,
            _json_dumps,
            _json_loads,
            _pull_worker_roles,
            reason_label,
            utcnow,
        )
        self.clear_live_progress(dispatch_id)
        now = utcnow()
        with self._tx() as (conn, pending):
            disp = conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ?", (dispatch_id,)).fetchone()
            if not disp:
                raise StoreError("dispatch_not_found", f"未找到执行记录: {dispatch_id}", status=404)
            run_id, card_id = disp["run_id"], disp["card_id"]
            run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            task = conn.execute("SELECT * FROM tasks WHERE run_id = ? AND card_id = ?", (run_id, card_id)).fetchone()
            if not run or not task:
                raise StoreError("task_not_found", "任务记录缺失", status=404)

            if disp["status"] in ("passed", "failed", "cancelled"):
                if disp["status"] == "cancelled" and stats:
                    existing = _json_loads(disp["stats_json"], {})
                    if not isinstance(existing, dict):
                        existing = {}
                    merged = {**existing, **stats}
                    conn.execute(
                        "UPDATE dispatches SET stats_json = ? WHERE dispatch_id = ?",
                        (_json_dumps(merged), dispatch_id),
                    )
                # Reverse-timing guard (P1-1 / P1-2): even if cancel_run or retry_card logically
                # cancelled this dispatch before JobDrainUnverified arrived, record physical drainHeld
                # so restart recovery still re-verifies drain, pruning skips its worktree, and any
                # racing re-queued task is blocked until drain is confirmed.
                # Monotonic guard (R7 P1): never flip an already-confirmed-drained dispatch back to held!
                if disp["status"] in ("cancelled", "failed") and str(reason_code or "") == "orphan_process_drain_unverified":
                    if self._is_dispatch_confirmed_drained(disp):
                        return self._project_run_detail_conn(conn, run["task_ref"])
                    existing_meta = _json_loads(disp["proc_meta_json"], {})
                    if not isinstance(existing_meta, dict):
                        existing_meta = {}
                    if isinstance(proc_meta, dict) and proc_meta:
                        held_meta = self._merge_hold_meta(existing_meta, proc_meta)
                    else:
                        held_meta = {**existing_meta, "drainHeld": True}
                        if held_meta.get("state") == "drained":
                            held_meta["state"] = "running"
                    _, zh_held = reason_label("orphan_process_drain_unverified")
                    conn.execute(
                        "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ?, "
                        "summary = COALESCE(?, summary) WHERE dispatch_id = ?",
                        ("orphan_process_drain_unverified", zh_held, _json_dumps(held_meta), summary or None, dispatch_id),
                    )
                    if task["status"] == "queued":
                        conn.execute(
                            "UPDATE tasks SET status = 'blocked_failed', active_dispatch_id = NULL, "
                            "reason_code = ?, reason_zh = ?, ended_at = ?, updated_at = ? "
                            "WHERE run_id = ? AND card_id = ?",
                            ("orphan_process_drain_unverified", zh_held, now, now, run_id, card_id),
                        )
                        self._cascade_upstream_failure(conn, run_id, now)
                        self._recompute_run_status(conn, pending, run_id, now)
                return self._project_run_detail_conn(conn, run["task_ref"])

            existing_held = self._is_dispatch_drain_held(disp)
            verified_clear_now = False
            cas_conflict = False
            if _verified_drain_cas is not None and disp["status"] in ("running", "verifying"):
                cur_cas = (disp["status"], disp["pid"], disp["pgid"], disp["proc_meta_json"])
                if cur_cas == _verified_drain_cas:
                    verified_clear_now = True
                    existing_held = False
                else:
                    cas_conflict = True
                    existing_held = True
            if existing_held and passed:
                raise StoreError(
                    "orphan_process_drain_unverified",
                    "旧执行容器或进程排空未确认，禁止结算为通过",
                    status=409,
                )
            code_norm, zh_norm = reason_label("completed" if passed else (reason_code or "headless_cli_failed"))
            if existing_held or cas_conflict:
                code_norm, zh_norm = reason_label("orphan_process_drain_unverified")
            if run["status"] == "cancelled" or (not passed and code_norm == "task_cancelled"):
                disp_status = "cancelled"
                if code_norm != "orphan_process_drain_unverified":
                    code_norm, zh_norm = reason_label("task_cancelled")
            else:
                disp_status = "passed" if passed else "failed"

            proc_meta_upd = disp["proc_meta_json"]
            if verified_clear_now:
                existing_meta = _json_loads(disp["proc_meta_json"], {})
                if not isinstance(existing_meta, dict):
                    existing_meta = {}
                cleared_meta = {
                    **existing_meta,
                    "state": "drained",
                    "drainHeld": False,
                    "procDrainUnverified": False,
                    "identityConflict": False,
                }
                proc_meta_upd = _json_dumps(cleared_meta)
                conn.execute(
                    "UPDATE dispatches SET status = ?, exit_code = ?, session_id = ?, actual_model = ?, "
                    "commit_sha = ?, summary = ?, reason_code = ?, reason_zh = ?, verify_failure_json = ?, "
                    "stats_json = ?, pid = NULL, pgid = NULL, proc_meta_json = ?, ended_at = ? WHERE dispatch_id = ?",
                    (
                        disp_status, exit_code, session_id or None, actual_model or None,
                        commit_sha or None, summary or None, code_norm, zh_norm,
                        _json_dumps(verify_failure) if verify_failure else None,
                        _json_dumps(stats) if stats else None, proc_meta_upd, now, dispatch_id,
                    ),
                )
            else:
                if code_norm == "orphan_process_drain_unverified" or existing_held:
                    existing_meta = _json_loads(disp["proc_meta_json"], {})
                    if not isinstance(existing_meta, dict):
                        existing_meta = {}
                    if isinstance(proc_meta, dict) and proc_meta:
                        held_meta = self._merge_hold_meta(existing_meta, proc_meta)
                    else:
                        held_meta = {**existing_meta, "drainHeld": True}
                        if held_meta.get("state") == "drained":
                            held_meta["state"] = "running"
                    proc_meta_upd = _json_dumps(held_meta)

                conn.execute(
                    "UPDATE dispatches SET status = ?, exit_code = ?, session_id = ?, actual_model = ?, "
                    "commit_sha = ?, summary = ?, reason_code = ?, reason_zh = ?, verify_failure_json = ?, "
                    "stats_json = ?, proc_meta_json = ?, ended_at = ? WHERE dispatch_id = ?",
                    (
                        disp_status, exit_code, session_id or None, actual_model or None,
                        commit_sha or None, summary or None, code_norm, zh_norm,
                        _json_dumps(verify_failure) if verify_failure else None,
                        _json_dumps(stats) if stats else None, proc_meta_upd, now, dispatch_id,
                    ),
                )

            # Only advance task state if this dispatch is still the active dispatch
            if task["active_dispatch_id"] == dispatch_id:
                if run["status"] == "cancelled" or (not passed and code_norm == "task_cancelled"):
                    conn.execute(
                        "UPDATE tasks SET status = 'cancelled', active_dispatch_id = NULL, "
                        "reason_code = 'task_cancelled', reason_zh = '已取消', ended_at = ?, updated_at = ? "
                        "WHERE run_id = ? AND card_id = ?",
                        (now, now, run_id, card_id),
                    )
                    self._cascade_upstream_failure(conn, run_id, now)
                elif passed:
                    conn.execute(
                        "UPDATE tasks SET status = 'passed', active_dispatch_id = NULL, commit_sha = ?, "
                        "reason_code = 'completed', reason_zh = '已完成', verify_failure_json = NULL, "
                        "review_feedback = NULL, delivery_json = ?, ended_at = ?, updated_at = ? WHERE run_id = ? AND card_id = ?",
                        (
                            commit_sha or None,
                            _json_dumps(delivery) if delivery else None,
                            now, now, run_id, card_id,
                        ),
                    )
                    conn.execute(
                        "UPDATE runs SET review_result_json = NULL, updated_at = ? WHERE run_id = ?",
                        (now, run_id),
                    )
                    self._append_event(
                        conn, pending,
                        kind="worker_handback", project_id=run["project_id"], task_ref=run["task_ref"],
                        sender_role=disp["role"], text=f"{disp['role']} 完成 {card_id}",
                        meta={"cardId": card_id, "dispatchId": dispatch_id, "commitSha": commit_sha},
                    )
                else:
                    run_atype = normalize_artifact_type(run["artifact_type"] if "artifact_type" in run.keys() else "code")
                    if run_atype == "controlled_op" and code_norm not in ("task_cancelled", "orphan_process_drain_unverified"):
                        # Fail-closed: once a controlled_op dispatch is claimed/entered, ANY failure/exception/restart
                        # leaves external state unknown -> force non-retryable readback_required_before_retry!
                        code_norm = "readback_required_before_retry"
                        zh_norm = "受控外部操作结果未知（异常/中断/超时），须先回读确认未生效才可显式人工重试"
                        conn.execute(
                            "UPDATE dispatches SET reason_code = ?, reason_zh = ? WHERE dispatch_id = ?",
                            (code_norm, zh_norm, dispatch_id),
                        )
                    if code_norm in REMOTE_POLICY_EXCLUDE_ROLE_REASONS:
                        excluded = {
                            str(r).strip().lower()
                            for r in _json_loads(task["excluded_roles_json"], [])
                            if str(r).strip()
                        }
                        policy_excluded = {
                            str(r).strip().lower()
                            for r in _json_loads(
                                task["policy_excluded_roles_json"] if "policy_excluded_roles_json" in task.keys() else "[]",
                                [],
                            )
                            if str(r).strip()
                        }
                        disp_role = str(disp["role"] or "").strip().lower()
                        if disp_role:
                            excluded.add(disp_role)
                            policy_excluded.add(disp_role)
                        excluded_sorted = sorted(excluded)
                        policy_excluded_sorted = sorted(policy_excluded)
                        eligible = {
                            str(r).strip().lower()
                            for r in _json_loads(task["eligible_roles_json"], list(_active_roles()))
                            if str(r).strip()
                        }
                        valid_targets = set(_active_roles()) | set(_pull_worker_roles())
                        remaining = (eligible & valid_targets) - excluded
                        if remaining and int(task["attempt"]) < int(task["max_attempts"]):
                            conn.execute(
                                "UPDATE tasks SET status = 'queued', active_dispatch_id = NULL, "
                                "excluded_roles_json = ?, policy_excluded_roles_json = ?, reason_code = ?, reason_zh = ?, "
                                "verify_failure_json = ?, updated_at = ? "
                                "WHERE run_id = ? AND card_id = ?",
                                (
                                    _json_dumps(excluded_sorted),
                                    _json_dumps(policy_excluded_sorted),
                                    code_norm, zh_norm,
                                    _json_dumps(verify_failure) if verify_failure else None,
                                    now, run_id, card_id,
                                ),
                            )
                        else:
                            conn.execute(
                                "UPDATE tasks SET status = 'blocked_failed', active_dispatch_id = NULL, "
                                "excluded_roles_json = ?, policy_excluded_roles_json = ?, reason_code = ?, reason_zh = ?, "
                                "verify_failure_json = ?, ended_at = ?, updated_at = ? "
                                "WHERE run_id = ? AND card_id = ?",
                                (
                                    _json_dumps(excluded_sorted),
                                    _json_dumps(policy_excluded_sorted),
                                    code_norm, zh_norm,
                                    _json_dumps(verify_failure) if verify_failure else None,
                                    now, now, run_id, card_id,
                                ),
                            )
                            self._cascade_upstream_failure(conn, run_id, now)
                    else:
                        infra = (
                            (code_norm == "headless_runner_interrupted" or is_infra_crash)
                            and code_norm not in NON_RETRYABLE_REASONS
                            and int(task["infra_retries"]) < MAX_INFRA_RETRIES
                        )
                        can_retry = (
                            code_norm not in NON_RETRYABLE_REASONS
                            and int(task["attempt"]) < int(task["max_attempts"])
                        )
                        if infra:
                            # Do not burn a worker attempt on daemon restart or <30s fast host infra crash
                            conn.execute(
                                "UPDATE tasks SET status = 'queued', active_dispatch_id = NULL, "
                                "attempt = MAX(0, attempt - 1), infra_retries = infra_retries + 1, "
                                "reason_code = ?, reason_zh = ?, verify_failure_json = ?, updated_at = ? "
                                "WHERE run_id = ? AND card_id = ?",
                                (
                                    code_norm, zh_norm,
                                    _json_dumps(verify_failure) if verify_failure else None,
                                    now, run_id, card_id,
                                ),
                            )
                        elif can_retry:
                            conn.execute(
                                "UPDATE tasks SET status = 'queued', active_dispatch_id = NULL, "
                                "reason_code = ?, reason_zh = ?, verify_failure_json = ?, updated_at = ? "
                                "WHERE run_id = ? AND card_id = ?",
                                (
                                    code_norm, zh_norm,
                                    _json_dumps(verify_failure) if verify_failure else None,
                                    now, run_id, card_id,
                                ),
                            )
                        else:
                            term_state = "blocked_failed" if code_norm in NON_RETRYABLE_REASONS else "failed_exhausted"
                            conn.execute(
                                "UPDATE tasks SET status = ?, active_dispatch_id = NULL, "
                                "reason_code = ?, reason_zh = ?, verify_failure_json = ?, ended_at = ?, updated_at = ? "
                                "WHERE run_id = ? AND card_id = ?",
                                (
                                    term_state, code_norm, zh_norm,
                                    _json_dumps(verify_failure) if verify_failure else None,
                                    now, now, run_id, card_id,
                                ),
                            )
                            self._cascade_upstream_failure(conn, run_id, now)
                    self._append_event(
                        conn, pending,
                        kind="worker_blocked", project_id=run["project_id"], task_ref=run["task_ref"],
                        sender_role=disp["role"], text=f"{disp['role']} 在 {card_id} 失败：{zh_norm}",
                        meta={
                            "cardId": card_id, "dispatchId": dispatch_id, "reasonCode": code_norm,
                            "reasonZh": zh_norm, "timeoutSeconds": int(task["timeout_seconds"]),
                            **_error_detail(summary),
                        },
                    )

            self._recompute_run_status(conn, pending, run_id, now)
            self._settle_unreachable_queued_mentions_conn(conn, pending, run_id, run["task_ref"], now=now)
            # Advance generation inside the _tx() lock before COMMIT so concurrent pre-commit readers cannot repopulate stale cache
            self._reliability_gen += 1
            self._reliability_cache.clear()
            return self._project_run_detail_conn(conn, run["task_ref"])

    def requeue_undelivered_dispatch(
        self,
        dispatch_id: str,
        *,
        summary: str = "",
        worktree_path: str | None = None,
    ) -> dict[str, Any]:
        """Atomically roll back a server-proven undelivered MCP claim without burning attempts or forcing controlled_op readback."""
        from .store import StoreError, reason_label, utcnow
        self.clear_live_progress(dispatch_id)
        now = utcnow()
        with self._tx() as (conn, pending):
            disp = conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ?", (dispatch_id,)).fetchone()
            if not disp:
                raise StoreError("dispatch_not_found", f"未找到执行记录: {dispatch_id}", status=404)
            run_id, card_id = disp["run_id"], disp["card_id"]
            run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            task = conn.execute("SELECT * FROM tasks WHERE run_id = ? AND card_id = ?", (run_id, card_id)).fetchone()
            if not run or not task:
                raise StoreError("task_not_found", "任务记录缺失", status=404)

            if disp["status"] in ("passed", "failed", "cancelled"):
                if disp["status"] == "cancelled" and worktree_path is not None:
                    clean_wt = str(worktree_path or "").strip()
                    if clean_wt:
                        conn.execute(
                            "UPDATE dispatches SET worktree_path = ? WHERE dispatch_id = ? "
                            "AND status = 'cancelled' AND COALESCE(worktree_path, '') = ''",
                            (clean_wt, dispatch_id),
                        )
                return self._project_run_detail_conn(conn, run["task_ref"])

            if worktree_path is None:
                disp_wt = disp["worktree_path"]
            else:
                clean_wt = str(worktree_path or "").strip()
                disp_wt = clean_wt or None

            if run["status"] == "cancelled" or task["status"] == "cancelled":
                _, zh_cancel = reason_label("task_cancelled")
                conn.execute(
                    "UPDATE dispatches SET status = 'cancelled', reason_code = 'task_cancelled', "
                    "reason_zh = ?, summary = ?, worktree_path = ?, ended_at = ? WHERE dispatch_id = ?",
                    (zh_cancel, summary or "任务已取消", disp_wt, now, dispatch_id),
                )
                return self._project_run_detail_conn(conn, run["task_ref"])

            requeue_zh = "未交付待核实领单已原子撤回队列"
            conn.execute(
                "UPDATE dispatches SET status = 'cancelled', reason_code = 'mcp_undelivered_requeued', "
                "reason_zh = ?, summary = ?, worktree_path = ?, ended_at = ? WHERE dispatch_id = ?",
                (requeue_zh, summary or requeue_zh, disp_wt, now, dispatch_id),
            )
            if task["active_dispatch_id"] == dispatch_id and task["status"] in ("running", "verifying"):
                conn.execute(
                    "UPDATE tasks SET status = 'queued', assigned_role = NULL, active_dispatch_id = NULL, "
                    "branch_name = NULL, worktree_path = NULL, attempt = MAX(0, attempt - 1), "
                    "reason_code = NULL, reason_zh = NULL, verify_failure_json = NULL, "
                    "started_at = CASE WHEN attempt <= 1 THEN NULL ELSE started_at END, "
                    "ended_at = NULL, updated_at = ? WHERE run_id = ? AND card_id = ?",
                    (now, run_id, card_id),
                )
            self._recompute_run_status(conn, pending, run_id, now)
            self._reliability_gen += 1
            self._reliability_cache.clear()
            return self._project_run_detail_conn(conn, run["task_ref"])

    def _cascade_upstream_failure(self, conn: sqlite3.Connection, run_id: str, now: str) -> None:
        from .store import _json_loads
        while True:
            rows = conn.execute("SELECT card_id, status, depends_on_json FROM tasks WHERE run_id = ?", (run_id,)).fetchall()
            failed_ids = {r["card_id"] for r in rows if r["status"] in ("failed_exhausted", "blocked_failed", "cancelled")}
            changed = False
            for r in rows:
                if r["status"] != "queued":
                    continue
                deps = _json_loads(r["depends_on_json"], [])
                if any(d in failed_ids for d in deps):
                    conn.execute(
                        "UPDATE tasks SET status = 'blocked_failed', reason_code = 'upstream_dependency_failed', "
                        "reason_zh = '上游依赖卡未通过', ended_at = ?, updated_at = ? WHERE run_id = ? AND card_id = ?",
                        (now, now, run_id, r["card_id"]),
                    )
                    changed = True
            if not changed:
                break

    def _recompute_run_status(
        self,
        conn: sqlite3.Connection,
        pending: list[dict[str, Any]],
        run_id: str,
        now: str,
    ) -> None:
        run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if not run or run["status"] in ("pending_approval", "accepted", "cancelled"):
            return
        tasks = conn.execute("SELECT status FROM tasks WHERE run_id = ?", (run_id,)).fetchall()
        states = [t["status"] for t in tasks]
        if any(s in ("queued", "running", "verifying") for s in states):
            new_status = "running"
        else:
            passed_cnt = sum(1 for s in states if s == "passed")
            if passed_cnt == len(states) and len(states) > 0:
                new_status = "ready_to_accept"
            elif passed_cnt > 0 and bool(run["allow_partial"]):
                new_status = "ready_to_accept"
            else:
                new_status = "failed"
        if new_status != run["status"]:
            conn.execute("UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?", (new_status, now, run_id))
            conn.execute("UPDATE projects SET updated_at = ? WHERE project_id = ?", (now, run["project_id"]))
            self._append_event(
                conn, pending,
                kind="workbench_sync", project_id=run["project_id"], task_ref=run["task_ref"],
                text=f"任务状态更新为 {new_status}", meta={"status": new_status},
            )

    def is_dispatch_cancelled(self, dispatch_id: str) -> bool:
        """Lightweight single-row check used by worker threads."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT d.status AS d_status, r.status AS r_status FROM dispatches d "
                "JOIN runs r ON r.run_id = d.run_id WHERE d.dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
            if not row:
                return True
            return row["d_status"] == "cancelled" or row["r_status"] == "cancelled"

    def is_dispatch_drain_held(self, dispatch_id: str) -> bool:
        """Lightweight single-row check for unverified process/container drain holds."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT status, pid, pgid, reason_code, proc_meta_json "
                "FROM dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
            return bool(row and self._is_dispatch_drain_held(row))

    def fail_unclaimable_tasks(
        self,
        available_roles: set[str],
        *,
        tx_fence: Callable[[], Any] | None = None,
        outdated_roles: set[str] | None = None,
    ) -> int:
        """Mark queued cards whose remaining eligible roles have zero ready CLIs so runs never stall forever."""
        from .store import _active_roles, _json_loads, utcnow
        now = utcnow()
        changed_count = 0
        with self._tx() as (conn, pending):
            with (tx_fence() if tx_fence is not None else nullcontext(True)) as fence_ok:
                if not fence_ok:
                    return 0
                runs = conn.execute("SELECT * FROM runs WHERE status = 'running' AND deleted = 0").fetchall()
                for run in runs:
                    run_id = run["run_id"]
                    tasks = conn.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run_id,)).fetchall()
                    status_by_id = {t["card_id"]: t["status"] for t in tasks}
                    run_touched = False
                    for t in tasks:
                        if t["status"] != "queued":
                            continue
                        deps = _json_loads(t["depends_on_json"], [])
                        if any(status_by_id.get(d) != "passed" for d in deps):
                            continue
                        eligible = set(_json_loads(t["eligible_roles_json"], list(_active_roles())))
                        excluded = set(_json_loads(t["excluded_roles_json"], []))
                        remaining = eligible - excluded
                        if not (remaining & available_roles):
                            version_blocked = bool(remaining & (outdated_roles or set()))
                            reason_code = "cli_version_outdated" if version_blocked else "headless_launch_failed"
                            reason_zh = (
                                "候选 CLI 版本低于最低兼容版本，请升级后重试"
                                if version_blocked else "无可用就绪 CLI 角色可执行该卡片"
                            )
                            conn.execute(
                                "UPDATE tasks SET status = 'blocked_failed', active_dispatch_id = NULL, "
                                "reason_code = ?, reason_zh = ?, "
                                "ended_at = ?, updated_at = ? WHERE run_id = ? AND card_id = ?",
                                (reason_code, reason_zh, now, now, run_id, t["card_id"]),
                            )
                            self._append_event(
                                conn, pending,
                                kind="worker_blocked", project_id=run["project_id"], task_ref=run["task_ref"],
                                text=(
                                    f"卡片 {t['card_id']} 的候选 CLI 版本过旧，已阻止认领"
                                    if version_blocked else f"卡片 {t['card_id']} 无可用 CLI 角色，已标记失败"
                                ),
                                meta={"cardId": t["card_id"], "reasonCode": reason_code},
                            )
                            run_touched = True
                            changed_count += 1
                    if run_touched:
                        self._cascade_upstream_failure(conn, run_id, now)
                        self._recompute_run_status(conn, pending, run_id, now)
        return changed_count

    def list_orphaned_dispatches(self, *, current_incarnation_id: str = "") -> list[dict[str, Any]]:
        """Inspect prior-incarnation active dispatches so scheduler can preserve worktree handoff diffs."""
        from .store import _json_loads
        with self._read() as conn:
            rows = conn.execute(
                "SELECT d.dispatch_id, d.run_id, d.card_id, d.attempt, d.role, d.incarnation_id, "
                "d.pid, d.pgid, d.proc_meta_json, "
                "d.worktree_path, d.branch_name, r.task_ref, r.base_commit, t.paths_json, "
                "p.workspace_path, p.readonly_mounts_json "
                "FROM dispatches d "
                "JOIN runs r ON r.run_id = d.run_id "
                "JOIN tasks t ON t.run_id = d.run_id AND t.card_id = d.card_id "
                "JOIN projects p ON p.project_id = r.project_id "
                "WHERE d.status IN ('running','verifying') AND r.deleted = 0 AND r.status = 'running'"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            inc = str(row["incarnation_id"] or "")
            if current_incarnation_id and inc == current_incarnation_id:
                continue
            mounts = [
                str(m.get("target") or "")
                for m in _json_loads(row["readonly_mounts_json"], [])
                if isinstance(m, dict) and m.get("target")
            ]
            out.append({
                "dispatchId": str(row["dispatch_id"]),
                "runId": str(row["run_id"]),
                "taskRef": str(row["task_ref"]),
                "cardId": str(row["card_id"]),
                "attempt": int(row["attempt"] or 1),
                "role": str(row["role"] or ""),
                "pid": int(row["pid"]) if row["pid"] is not None else None,
                "pgid": int(row["pgid"]) if row["pgid"] is not None else None,
                "procMeta": _json_loads(row["proc_meta_json"], {}),
                "repoPath": str(row["workspace_path"] or ""),
                "baseCommit": str(row["base_commit"] or "HEAD"),
                "paths": _json_loads(row["paths_json"], []),
                "worktreePath": str(row["worktree_path"] or ""),
                "branchName": str(row["branch_name"] or ""),
                "mountTargets": mounts,
            })
        return out

    @staticmethod
    def _identity_matches_for_merge(existing_meta: dict[str, Any], incoming_meta: dict[str, Any]) -> bool:
        """True iff incoming metadata belongs to the same execution token & container identity.

        Identity-less flag updates (no runToken, containerName, pid, pgid, startTicks) are allowed
        as non-conflicting updates; any asymmetric or mismatched identity fails closed.
        """
        ex_tok = str(existing_meta.get("runToken") or "").strip()
        in_tok = str(incoming_meta.get("runToken") or "").strip()
        ex_cn = str(existing_meta.get("containerName") or "").strip()
        in_cn = str(incoming_meta.get("containerName") or "").strip()
        ex_has_proc = any(existing_meta.get(k) not in (None, "") for k in ("pid", "pgid", "startTicks"))
        in_has_proc = any(incoming_meta.get(k) not in (None, "") for k in ("pid", "pgid", "startTicks"))
        in_has_id = bool(in_tok or in_cn or in_has_proc)
        if not in_has_id:
            return True
        if ex_tok and in_tok:
            if ex_tok != in_tok:
                return False
        elif ex_tok and (in_cn or in_has_proc):
            return False
        elif in_tok and (ex_cn or ex_has_proc or existing_meta.get("isolated") is True):
            return False
        if ex_cn and in_cn:
            if ex_cn != in_cn:
                return False
        elif ex_cn and (in_tok or in_has_proc):
            return False
        elif in_cn and (ex_tok or ex_has_proc):
            return False
        if ex_has_proc and in_has_proc:
            for k in ("pid", "pgid", "startTicks"):
                ev = existing_meta.get(k)
                iv = incoming_meta.get(k)
                if ev not in (None, "") and iv not in (None, "") and str(ev) != str(iv):
                    return False
        return True

    @staticmethod
    def _has_sql_json_proc_conflict(
        proc_meta: dict[str, Any],
        *,
        pid: int | None,
        pgid: int | None,
    ) -> bool:
        """True iff SQL pid/pgid conflicts with a recorded JSON proc_meta pid/pgid."""
        if not isinstance(proc_meta, dict):
            return False
        json_pid = proc_meta.get("pid")
        if pid is not None and json_pid not in (None, "") and str(json_pid) != str(pid):
            return True
        json_pgid = proc_meta.get("pgid")
        if pgid is not None and json_pgid not in (None, "") and str(json_pgid) != str(pgid):
            return True
        return False

    @staticmethod
    def _identity_matches_for_drain_clear(
        existing_meta: dict[str, Any],
        incoming_meta: dict[str, Any],
        *,
        existing_pid: int | None = None,
        existing_pgid: int | None = None,
    ) -> bool:
        """Strict authorization check before a `state='drained'` callback may clear a hold.

        Unlike `_identity_matches_for_merge` (which allows anonymous hold-flag additions),
        completion clearing MUST present matching identity proof whenever any token, container,
        isolation flag, or process identity (JSON or SQL pid/pgid) is recorded.
        """
        # P2-1: Reject if SQL pid/pgid conflicts with JSON proc_meta pid/pgid or incoming pid/pgid.
        from .store import TeamUpStore
        if TeamUpStore._has_sql_json_proc_conflict(existing_meta, pid=existing_pid, pgid=existing_pgid):
            return False
        in_pid = incoming_meta.get("pid")
        if existing_pid is not None and in_pid not in (None, "") and str(in_pid) != str(existing_pid):
            return False
        in_pgid = incoming_meta.get("pgid")
        if existing_pgid is not None and in_pgid not in (None, "") and str(in_pgid) != str(existing_pgid):
            return False
        ex_tok = str(existing_meta.get("runToken") or "").strip()
        in_tok = str(incoming_meta.get("runToken") or "").strip()
        if ex_tok and in_tok != ex_tok:
            return False
        ex_cn = str(existing_meta.get("containerName") or "").strip()
        in_cn = str(incoming_meta.get("containerName") or "").strip()
        if existing_meta.get("isolated") is True and not ex_cn:
            return False
        if ex_cn and in_cn != ex_cn:
            return False
        if not ex_tok and not ex_cn:
            # Legacy or process-only record: require every recorded pid/pgid/startTicks to match exactly.
            required_proc: dict[str, Any] = {}
            for k in ("pid", "pgid", "startTicks"):
                ev = existing_meta.get(k)
                if ev not in (None, ""):
                    required_proc[k] = ev
            if "pid" not in required_proc and existing_pid is not None:
                required_proc["pid"] = existing_pid
            if "pgid" not in required_proc and existing_pgid is not None:
                required_proc["pgid"] = existing_pgid
            if required_proc:
                for k, ev in required_proc.items():
                    iv = incoming_meta.get(k)
                    if iv in (None, "") or str(iv) != str(ev):
                        return False
        return TeamUpStore._identity_matches_for_merge(existing_meta, incoming_meta)

    @staticmethod
    def _merge_hold_meta(existing_meta: dict[str, Any], incoming_meta: dict[str, Any]) -> dict[str, Any]:
        """Monotonically merge hold metadata while freezing the first container/process identity."""
        from .store import TeamUpStore
        merged = dict(existing_meta)
        same_gen = TeamUpStore._identity_matches_for_merge(existing_meta, incoming_meta)
        frozen_keys = ("containerName", "workspace", "runToken", "isolated", "phase", "checkName", "pid", "pgid", "sid", "startTicks")
        if same_gen:
            for k, v in incoming_meta.items():
                if k in frozen_keys and v in (None, ""):
                    continue
                if k in frozen_keys and k in merged and merged.get(k) not in (None, ""):
                    continue
                if k == "state" and merged.get("state") == "cleanup_pending":
                    continue
                if k == "procDrainUnverified":
                    merged[k] = bool(merged.get(k) is True or v is True)
                    continue
                if k == "identityConflict":
                    merged[k] = bool(merged.get(k) is True or v is True)
                    continue
                merged[k] = v
        else:
            # Cross-generation conflict: never splice PID/PGID/container/token identity from another run.
            merged["identityConflict"] = True
            if incoming_meta.get("state") == "cleanup_pending" and merged.get("state") != "cleanup_pending":
                merged["state"] = "cleanup_pending"
        merged["drainHeld"] = True
        if merged.get("state") == "drained":
            merged["state"] = "running"
        if existing_meta.get("procDrainUnverified") is True or incoming_meta.get("procDrainUnverified") is True:
            merged["procDrainUnverified"] = True
        if existing_meta.get("identityConflict") is True:
            merged["identityConflict"] = True
        return merged

    @staticmethod
    def _is_dispatch_drain_held(row: sqlite3.Row) -> bool:
        """True iff this dispatch row represents a physically unverified process drain
        (including legacy pre-v0.5.0 cancelled rows that still carry a PID/PGID with no drain proof)."""
        from .store import _json_loads
        meta = _json_loads(row["proc_meta_json"], {})
        if not isinstance(meta, dict):
            meta = {}
        if (
            meta.get("drainHeld") is True
            or str(meta.get("state") or "") == "cleanup_pending"
            or meta.get("procDrainUnverified") is True
            or meta.get("identityConflict") is True
        ):
            return True
        keys = row.keys()
        if "status" in keys and str(row["status"] or "") == "cancelled":
            has_pid = "pid" in keys and row["pid"] is not None
            has_pgid = "pgid" in keys and row["pgid"] is not None
            if has_pid or has_pgid:
                return True
        if str(meta.get("state") or "") == "drained":
            return False
        if str(row["reason_code"] or "") == "orphan_process_drain_unverified":
            return True
        return False

    @staticmethod
    def _drain_held_sql_predicate(alias: str = "") -> str:
        """Canonical SQL pre-filter matching `_is_dispatch_drain_held` across all store queries."""
        p = str(alias or "")
        return (
            f"({p}reason_code = 'orphan_process_drain_unverified' "
            f"OR {p}proc_meta_json LIKE '%\"drainHeld\":true%' "
            f"OR {p}proc_meta_json LIKE '%\"state\":\"cleanup_pending\"%' "
            f"OR {p}proc_meta_json LIKE '%\"procDrainUnverified\":true%' "
            f"OR {p}proc_meta_json LIKE '%\"identityConflict\":true%' "
            f"OR ({p}status = 'cancelled' AND ({p}pid IS NOT NULL OR {p}pgid IS NOT NULL)))"
        )

    @staticmethod
    def _normalize_wt_key(path_str: Any) -> str:
        raw = str(path_str or "").strip()
        if not raw:
            return ""
        if os.name == "nt" and raw.startswith("\\\\?\\"):
            raw = raw[4:]
        return os.path.normcase(os.path.normpath(raw))

    def _collect_retained_worktree_sets(self, conn: sqlite3.Connection) -> tuple[set[tuple[str, str]], set[str]]:
        """Collect cards/worktrees that must be retained on disk (e.g. failed mount restore) without faking drainHeld."""
        from .store import _WORKTREE_RETAINED_REASON_CODES
        codes = tuple(sorted(_WORKTREE_RETAINED_REASON_CODES))
        if not codes:
            return set(), set()
        placeholders = ",".join("?" for _ in codes)
        retained_cards: set[tuple[str, str]] = set()
        retained_wts: set[str] = set()
        disp_rows = conn.execute(
            f"SELECT run_id, card_id, worktree_path FROM dispatches WHERE reason_code IN ({placeholders})",
            codes,
        ).fetchall()
        for dr in disp_rows:
            wt_raw = str(dr["worktree_path"] or "").strip()
            if wt_raw:
                retained_wts.add(wt_raw)
                norm_wt = self._normalize_wt_key(wt_raw)
                if norm_wt:
                    retained_wts.add(norm_wt)
            else:
                retained_cards.add((str(dr["run_id"]), str(dr["card_id"])))
        task_rows = conn.execute(
            f"SELECT run_id, card_id, worktree_path FROM tasks WHERE reason_code IN ({placeholders})",
            codes,
        ).fetchall()
        for tr in task_rows:
            retained_cards.add((str(tr["run_id"]), str(tr["card_id"])))
            wt_raw = str(tr["worktree_path"] or "").strip()
            if wt_raw:
                retained_wts.add(wt_raw)
                norm_wt = self._normalize_wt_key(wt_raw)
                if norm_wt:
                    retained_wts.add(norm_wt)
        return retained_cards, retained_wts

    def _collect_drain_held_sets(self, conn: sqlite3.Connection) -> tuple[set[tuple[str, str]], set[str]]:
        """Single shared source of truth for unverified drain holds across startup recovery and terminal pruning."""
        held_rows = conn.execute(
            "SELECT run_id, card_id, status, pid, pgid, worktree_path, reason_code, proc_meta_json "
            "FROM dispatches "
            f"WHERE {self._drain_held_sql_predicate()}"
        ).fetchall()
        held_cards: set[tuple[str, str]] = set()
        held_wts: set[str] = set()
        for hr in held_rows:
            if not self._is_dispatch_drain_held(hr):
                continue
            held_cards.add((str(hr["run_id"]), str(hr["card_id"])))
            if hr["worktree_path"]:
                held_wts.add(str(hr["worktree_path"]))
        return held_cards, held_wts

    @staticmethod
    def _is_dispatch_confirmed_drained(row: sqlite3.Row) -> bool:
        """True iff this dispatch has already been authoritatively confirmed physically drained."""
        from .store import _json_loads
        meta = _json_loads(row["proc_meta_json"], {})
        if not isinstance(meta, dict):
            meta = {}
        return (
            str(meta.get("state") or "") == "drained"
            and not meta.get("drainHeld")
            and not meta.get("procDrainUnverified")
            and not meta.get("identityConflict")
            and row["pid"] is None
            and row["pgid"] is None
        )

    def _card_has_unverified_drain(self, conn: sqlite3.Connection, run_id: str, card_id: str) -> bool:
        rows = conn.execute(
            "SELECT status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
            f"WHERE run_id = ? AND card_id = ? AND {self._drain_held_sql_predicate()}",
            (run_id, card_id),
        ).fetchall()
        return any(self._is_dispatch_drain_held(r) for r in rows)

    def _verify_and_clear_card_drain_holds(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        card_ids: Iterable[str],
        drain_orphan: Callable[[dict[str, Any]], tuple[bool, list[int]]] | None = None,
    ) -> None:
        """Fail-closed check: refuse re-queueing any card whose prior generation has an unverified drain.

        If `drain_orphan` is supplied and confirms the held dispatch is now drained, clears the hold.
        """
        from .store import StoreError, _json_dumps, _json_loads
        cids = list(dict.fromkeys(str(c) for c in card_ids if c))
        if not cids:
            return
        placeholders = ",".join("?" for _ in cids)
        rows = conn.execute(
            f"SELECT dispatch_id, card_id, status, pid, pgid, reason_code, proc_meta_json, worktree_path "
            f"FROM dispatches WHERE run_id = ? AND card_id IN ({placeholders}) "
            f"AND {self._drain_held_sql_predicate()}",
            [run_id, *cids],
        ).fetchall()
        for r in rows:
            if not self._is_dispatch_drain_held(r):
                continue
            pid = int(r["pid"]) if r["pid"] is not None else None
            pgid = int(r["pgid"]) if r["pgid"] is not None else None
            meta = _json_loads(r["proc_meta_json"], {})
            if not isinstance(meta, dict):
                meta = {}
            drained = False
            if self._has_sql_json_proc_conflict(meta, pid=pid, pgid=pgid):
                drained = False
            elif drain_orphan is not None:
                drained, _ = drain_orphan({
                    "dispatchId": str(r["dispatch_id"]),
                    "pid": pid,
                    "pgid": pgid,
                    "procMeta": meta,
                    "worktreePath": str(r["worktree_path"] or ""),
                })
            if not drained:
                raise StoreError(
                    "orphan_process_drain_unverified",
                    f"卡片 {r['card_id']} 的旧执行进程组排空尚未核实，禁止重派，请先确认旧进程已退出。",
                    status=409,
                    details={"cardId": str(r["card_id"]), "dispatchId": str(r["dispatch_id"])},
                )
            conn.execute(
                "UPDATE dispatches SET pid = NULL, pgid = NULL, proc_meta_json = ? WHERE dispatch_id = ?",
                (_json_dumps({**meta, "state": "drained", "drainHeld": False, "procDrainUnverified": False, "identityConflict": False}), r["dispatch_id"]),
            )

    def _cancel_active_dispatch_locked(
        self,
        conn: sqlite3.Connection,
        dispatch_id: str,
        *,
        reason_code: str,
        reason_zh: str,
        now: str,
    ) -> tuple[int | None, bool]:
        """Atomically cancel an active dispatch inside `_tx()`, stamping `drainHeld: true` whenever
        a subprocess was launched (`launching`/`running`) or registered (`pid`/`pgid`).

        Any concurrent scheduler claim, duplicate cancel/prune, or daemon restart immediately sees
        `drainHeld: true` in the same SQLite transaction until `drain_dispatches` or restart recovery
        verifies physical process-group drain.
        """
        from .store import _json_dumps, _json_loads, reason_label
        row = conn.execute(
            "SELECT dispatch_id, status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
            "WHERE dispatch_id = ? AND status IN ('running','verifying')",
            (dispatch_id,),
        ).fetchone()
        if not row:
            return None, False
        self.clear_live_progress(dispatch_id)
        meta = _json_loads(row["proc_meta_json"], {})
        if not isinstance(meta, dict):
            meta = {}
        meta_state = str(meta.get("state") or "")
        already_held = self._is_dispatch_drain_held(row)
        needs_hold = (
            already_held
            or row["pid"] is not None
            or row["pgid"] is not None
            or meta_state in ("launching", "running", "cleanup_pending")
            or meta.get("workerEntered") is True
            or meta.get("drainHeld") is True
            or meta.get("procDrainUnverified") is True
            or str(row["reason_code"] or "") == "orphan_process_drain_unverified"
        )
        eff_rc, eff_zh = (
            reason_label("orphan_process_drain_unverified")
            if already_held
            else (reason_code, reason_zh)
        )
        if needs_hold:
            held_meta = {**meta, "drainHeld": True}
            if held_meta.get("state") == "drained":
                held_meta["state"] = "running"
            proc_meta_sql = _json_dumps(held_meta)
        else:
            proc_meta_sql = row["proc_meta_json"]
        conn.execute(
            "UPDATE dispatches SET status = 'cancelled', reason_code = ?, reason_zh = ?, "
            "proc_meta_json = ?, ended_at = ? WHERE dispatch_id = ?",
            (eff_rc, eff_zh, proc_meta_sql, now, dispatch_id),
        )
        return (int(row["pid"]) if row["pid"] else None), needs_hold

    def _apply_drain_held_locked(
        self,
        conn: sqlite3.Connection,
        pending: list[dict[str, Any]],
        row: sqlite3.Row,
        *,
        now: str,
    ) -> bool:
        """Atomically persist unverified drain-hold on `row` and block any still-queued task for that card.

        Monotonic: never overwrites a dispatch already authoritatively confirmed `drained`.
        Returns True if the hold was applied, False if the dispatch was already confirmed drained.
        """
        from .store import _json_dumps, _json_loads, reason_label
        if self._is_dispatch_confirmed_drained(row):
            return False
        _, zh_held = reason_label("orphan_process_drain_unverified")
        meta = _json_loads(row["proc_meta_json"], {})
        if not isinstance(meta, dict):
            meta = {}
        held_meta = {**meta, "drainHeld": True}
        if held_meta.get("state") == "drained":
            held_meta["state"] = "running"
        conn.execute(
            "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ? WHERE dispatch_id = ?",
            ("orphan_process_drain_unverified", zh_held, _json_dumps(held_meta), row["dispatch_id"]),
        )
        task = conn.execute(
            "SELECT status FROM tasks WHERE run_id = ? AND card_id = ?",
            (row["run_id"], row["card_id"]),
        ).fetchone()
        if task and task["status"] == "queued":
            conn.execute(
                "UPDATE tasks SET status = 'blocked_failed', active_dispatch_id = NULL, "
                "reason_code = ?, reason_zh = ?, ended_at = ?, updated_at = ? "
                "WHERE run_id = ? AND card_id = ?",
                ("orphan_process_drain_unverified", zh_held, now, now, row["run_id"], row["card_id"]),
            )
            self._cascade_upstream_failure(conn, str(row["run_id"]), now)
            self._recompute_run_status(conn, pending, str(row["run_id"]), now)
        return True

    def drain_dispatches(
        self,
        dispatch_ids: Iterable[str],
        *,
        drain_orphan: Callable[[dict[str, Any]], tuple[bool, list[int]]],
    ) -> tuple[bool, list[str]]:
        """Verify physical drain of cancelled dispatches using full persisted identity (pid/pgid/procMeta/worktree).

        Symmetric CAS on BOTH success and failure:
        - Clears `drainHeld` ONLY on the exact verified generation.
        - On failure, re-checks current DB state inside `_tx()`: if the dispatch was already
          confirmed `drained` concurrently (by worker or another request), never overwrites it;
          if its identity updated (e.g., `launching` gained a real PID/PGID), re-probes it.
        """
        from .store import _json_dumps, _json_loads, utcnow
        ids = list(dict.fromkeys(str(d) for d in dispatch_ids if d))
        if not ids:
            return True, []
        unverified: list[str] = []
        for did in ids:
            verified_clean = False
            recorded_unverified = False
            for _attempt in range(3):
                with self._read() as conn:
                    row = conn.execute(
                        "SELECT dispatch_id, run_id, card_id, status, pid, pgid, reason_code, proc_meta_json, worktree_path "
                        "FROM dispatches WHERE dispatch_id = ?",
                        (did,),
                    ).fetchone()
                if not row or not self._is_dispatch_drain_held(row):
                    verified_clean = True
                    break
                snap_pid = row["pid"]
                snap_pgid = row["pgid"]
                snap_meta_raw = row["proc_meta_json"]
                meta = _json_loads(snap_meta_raw, {})
                if not isinstance(meta, dict):
                    meta = {}
                snap_pid_int = int(snap_pid) if snap_pid is not None else None
                snap_pgid_int = int(snap_pgid) if snap_pgid is not None else None
                if self._has_sql_json_proc_conflict(meta, pid=snap_pid_int, pgid=snap_pgid_int):
                    drained = False
                else:
                    drained, _ = drain_orphan({
                        "dispatchId": did,
                        "pid": snap_pid_int,
                        "pgid": snap_pgid_int,
                        "procMeta": meta,
                        "worktreePath": str(row["worktree_path"] or ""),
                    })
                with self._tx() as (conn, pending):
                    cur = conn.execute(
                        "SELECT dispatch_id, run_id, card_id, status, pid, pgid, reason_code, proc_meta_json "
                        "FROM dispatches WHERE dispatch_id = ?",
                        (did,),
                    ).fetchone()
                    if not cur or not self._is_dispatch_drain_held(cur):
                        # Already authoritatively drained by worker or concurrent request — monotonic!
                        verified_clean = True
                        break
                    if (cur["pid"], cur["pgid"], cur["proc_meta_json"]) != (snap_pid, snap_pgid, snap_meta_raw):
                        # Late registration updated this dispatch while probing -> re-probe updated identity!
                        continue
                    if drained:
                        conn.execute(
                            "UPDATE dispatches SET pid = NULL, pgid = NULL, proc_meta_json = ? WHERE dispatch_id = ?",
                            (_json_dumps({**meta, "state": "drained", "drainHeld": False, "procDrainUnverified": False, "identityConflict": False}), did),
                        )
                        verified_clean = True
                        break
                    # Same unverified held generation: persist fail-closed hold atomically inside this tx.
                    self._apply_drain_held_locked(conn, pending, cur, now=utcnow())
                    recorded_unverified = True
                    verified_clean = False
                    break
            if not verified_clean:
                if not recorded_unverified:
                    with self._tx() as (conn, pending):
                        cur = conn.execute(
                            "SELECT dispatch_id, run_id, card_id, status, pid, pgid, reason_code, proc_meta_json "
                            "FROM dispatches WHERE dispatch_id = ?",
                            (did,),
                        ).fetchone()
                        if not cur or not self._is_dispatch_drain_held(cur):
                            verified_clean = True
                        else:
                            self._apply_drain_held_locked(conn, pending, cur, now=utcnow())
                if not verified_clean:
                    unverified.append(did)
        if unverified:
            return False, unverified
        return True, []

    def mark_dispatches_drain_held(self, dispatch_ids: Iterable[str]) -> None:
        """Mark cancelled dispatches physically drain-held when drain could not be verified (monotonic: never flips confirmed drained)."""
        from .store import utcnow
        ids = [str(d) for d in dispatch_ids if d]
        if not ids:
            return
        now = utcnow()
        with self._tx() as (conn, pending):
            for did in ids:
                row = conn.execute(
                    "SELECT dispatch_id, run_id, card_id, status, pid, pgid, reason_code, proc_meta_json "
                    "FROM dispatches WHERE dispatch_id = ?",
                    (did,),
                ).fetchone()
                if not row:
                    continue
                self._apply_drain_held_locked(conn, pending, row, now=now)

    def recover_orphaned_dispatches(
        self,
        *,
        is_pid_alive: Callable[[int], bool] | None = None,
        drain_orphan: Callable[[dict[str, Any]], tuple[bool, list[int]]] | None = None,
        current_incarnation_id: str = "",
        runtime: Any | None = None,
    ) -> tuple[int, list[int]]:
        """On daemon startup, drain & verify prior-incarnation active or drain-held dispatches before settling."""
        from .store import _json_dumps, _json_loads
        with self._read() as conn:
            stale = conn.execute(
                "SELECT d.dispatch_id, d.status, d.reason_code, d.pid, d.pgid, d.proc_meta_json, "
                "d.worktree_path, d.incarnation_id, r.task_ref "
                "FROM dispatches d "
                "LEFT JOIN runs r ON r.run_id = d.run_id "
                "WHERE d.status IN ('running','verifying') "
                f"   OR {self._drain_held_sql_predicate('d.')}"
            ).fetchall()
        recovered = 0
        orphan_pids: list[int] = []
        cleared_task_refs: list[str] = []
        for row in stale:
            inc = str(row["incarnation_id"] or "")
            if current_incarnation_id and inc == current_incarnation_id:
                continue
            pid = int(row["pid"]) if row["pid"] is not None else None
            pgid = int(row["pgid"]) if row["pgid"] is not None else None
            proc_meta = _json_loads(row["proc_meta_json"], {})
            if not isinstance(proc_meta, dict):
                proc_meta = {}
            was_settled_held = str(row["status"] or "") in ("failed", "cancelled")
            if was_settled_held and not self._is_dispatch_drain_held(row):
                continue
            if (
                was_settled_held
                and str(row["status"] or "") == "cancelled"
                and pgid is None
                and not proc_meta
                and str(row["reason_code"] or "") != "orphan_process_drain_unverified"
            ):
                # Legacy pre-v0.5.0 cancelled row (pid only, pgid=NULL, proc_meta_json=NULL):
                # keep protected from worktree pruning without blindly probing/killing a possibly recycled PID.
                continue
            if drain_orphan is not None:
                if self._has_sql_json_proc_conflict(proc_meta, pid=pid, pgid=pgid):
                    drained, killed_ids = False, []
                else:
                    drained, killed_ids = drain_orphan({
                        "dispatchId": str(row["dispatch_id"]),
                        "pid": pid,
                        "pgid": pgid,
                        "procMeta": proc_meta,
                        "worktreePath": str(row["worktree_path"] or ""),
                    })
                orphan_pids.extend(int(x) for x in killed_ids if type(x) is int and x > 0)
                if was_settled_held:
                    if drained:
                        cleared_ok = False
                        with self._tx() as (conn, _):
                            cur = conn.execute(
                                "SELECT status, pid, pgid, reason_code, proc_meta_json FROM dispatches WHERE dispatch_id = ?",
                                (row["dispatch_id"],),
                            ).fetchone()
                            if (
                                cur
                                and self._is_dispatch_drain_held(cur)
                                and (cur["pid"], cur["pgid"], cur["proc_meta_json"])
                                == (row["pid"], row["pgid"], row["proc_meta_json"])
                            ):
                                cur_meta = _json_loads(cur["proc_meta_json"], {})
                                if not isinstance(cur_meta, dict):
                                    cur_meta = {}
                                conn.execute(
                                    "UPDATE dispatches SET pid = NULL, pgid = NULL, proc_meta_json = ? WHERE dispatch_id = ?",
                                    (_json_dumps({**cur_meta, "state": "drained", "drainHeld": False, "procDrainUnverified": False, "identityConflict": False}), row["dispatch_id"]),
                                )
                                cleared_ok = True
                        if cleared_ok:
                            recovered += 1
                            if row["task_ref"] and str(row["task_ref"]) not in cleared_task_refs:
                                cleared_task_refs.append(str(row["task_ref"]))
                    else:
                        self.mark_dispatches_drain_held([str(row["dispatch_id"])])
                    continue
                if not drained:
                    self.finish_dispatch(
                        row["dispatch_id"],
                        passed=False,
                        reason_code="orphan_process_drain_unverified",
                        summary="重启恢复时无法确认旧执行进程组已排空，已阻断自动续派，请人工核查后再重试。",
                    )
                    recovered += 1
                    continue
            else:
                if was_settled_held:
                    continue
                if pid and (is_pid_alive is None or is_pid_alive(pid)):
                    orphan_pids.append(pid)
            if drain_orphan is not None:
                self.finish_dispatch(
                    row["dispatch_id"],
                    passed=False,
                    reason_code="headless_runner_interrupted",
                    _verified_drain_cas=(row["status"], row["pid"], row["pgid"], row["proc_meta_json"]),
                )
                if (
                    not self.is_dispatch_drain_held(str(row["dispatch_id"]))
                    and row["task_ref"]
                    and str(row["task_ref"]) not in cleared_task_refs
                ):
                    cleared_task_refs.append(str(row["task_ref"]))
            else:
                self.finish_dispatch(row["dispatch_id"], passed=False, reason_code="headless_runner_interrupted")
            recovered += 1
        if runtime is not None:
            # Also catch terminal non-held worktrees whose drain was confirmed & persisted right before
            # an abrupt exit skipped scheduler._execute_job's finally cleanup (R8 P2). Uses the shared
            # `_collect_drain_held_sets` (protecting both v0.5.0 holds and legacy v0.4.0 cancelled rows
            # with unverified PID/PGID) and `existing_only=True` so already-removed paths never re-run Git.
            with self._read() as conn:
                terminal_wt_rows = conn.execute(
                    "SELECT DISTINCT r.run_id, r.task_ref, t.card_id, "
                    "t.worktree_path AS task_wt, d.worktree_path AS disp_wt "
                    "FROM runs r "
                    "JOIN tasks t ON t.run_id = r.run_id "
                    "LEFT JOIN dispatches d ON d.run_id = t.run_id AND d.card_id = t.card_id "
                    "WHERE r.status IN ('accepted','failed','cancelled') "
                    "AND t.status IN ('passed','failed_exhausted','blocked_failed','cancelled') "
                    "AND (r.status = 'accepted' OR t.status != 'passed') "
                    "AND (COALESCE(t.worktree_path, '') != '' OR COALESCE(d.worktree_path, '') != '')"
                ).fetchall()
                held_cards, held_wts = self._collect_drain_held_sets(conn)
                retained_cards, retained_wts = self._collect_retained_worktree_sets(conn)
            protected_cards = held_cards | retained_cards
            protected_wts = set(held_wts) | set(retained_wts)
            for wt_item in list(held_wts):
                norm_wt = self._normalize_wt_key(wt_item)
                if norm_wt:
                    protected_wts.add(norm_wt)
            for tr in terminal_wt_rows:
                tref = str(tr["task_ref"] or "")
                if not tref or tref in cleared_task_refs:
                    continue
                if (str(tr["run_id"]), str(tr["card_id"])) in protected_cards:
                    continue
                for wt_cand in (tr["task_wt"], tr["disp_wt"]):
                    if not wt_cand:
                        continue
                    wt_str = str(wt_cand)
                    if wt_str in protected_wts or self._normalize_wt_key(wt_str) in protected_wts:
                        continue
                    if Path(wt_str).exists():
                        cleared_task_refs.append(tref)
                        break
            for tref in cleared_task_refs:
                self.prune_terminal_worktrees(runtime, tref, existing_only=True)
        return recovered, orphan_pids
