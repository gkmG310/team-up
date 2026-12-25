"""Discussion state lock and Lead Blueprint persistence mixin extracted from the canonical store."""
from __future__ import annotations

import sqlite3
from typing import Any, Callable, Iterable


class StoreDiscussionsMixin:
    # ── Discussion State Persistence (leadDiscuss / lock enforcement) ─────────

    def begin_discussion_ingress(
        self,
        *,
        project_id: str,
        task_ref: str,
        discussion_id: str,
        messages: list[dict[str, str]],
        client_state: dict[str, Any] | None = None,
        has_explicit_disc_id: bool = False,
    ) -> tuple[int, dict[str, Any] | None, dict[str, Any], bool]:
        """Atomically fold and persist discussion lock/constraints before invoking slow Lead CLI."""
        from .store import StoreError, _json_dumps, _json_loads, utcnow
        from trisession.lead_router import advance_discussion_state

        pid = str(project_id or "proj-default").strip() or "proj-default"
        tref = str(task_ref or "").strip()
        did = str(discussion_id or "").strip()
        explicit_flag = 1 if has_explicit_disc_id else 0
        now = utcnow()
        with self._tx() as (conn, _):
            if has_explicit_disc_id and did:
                owner = conn.execute(
                    "SELECT project_id FROM discussion_states WHERE discussion_id = ? AND is_explicit = 1 LIMIT 1",
                    (did,),
                ).fetchone()
                if owner and str(owner["project_id"]) != pid:
                    raise StoreError("project_id_mismatch", "讨论标识与所属项目不匹配", status=409)
            row = conn.execute(
                "SELECT task_ref, is_explicit, state_seq, state_json FROM discussion_states "
                "WHERE project_id = ? AND discussion_id = ?",
                (pid, did),
            ).fetchone()
            prev_seq = int(row["state_seq"]) if row else 0
            prev_tref = str(row["task_ref"] or "") if row else ""
            prev_explicit = int(row["is_explicit"]) if row else 0
            stored_state = _json_loads(row["state_json"], None) if row else None
            prev_locked = bool(stored_state.get("dispatchLocked")) if isinstance(stored_state, dict) else False

            effective_prior: dict[str, Any] | None = None
            if isinstance(stored_state, dict):
                effective_prior = {
                    "dispatchLocked": bool(stored_state.get("dispatchLocked")),
                    "constraints": list(stored_state.get("constraints") or []),
                    "pinnedGoal": str(stored_state.get("pinnedGoal") or ""),
                }
                if isinstance(client_state, dict):
                    if client_state.get("dispatchLocked") is True:
                        effective_prior["dispatchLocked"] = True
                    for c in client_state.get("constraints") or []:
                        if isinstance(c, str) and c and c not in effective_prior["constraints"] and len(effective_prior["constraints"]) < 24:
                            effective_prior["constraints"].append(c)
                    if not effective_prior["pinnedGoal"] and isinstance(client_state.get("pinnedGoal"), str):
                        effective_prior["pinnedGoal"] = client_state["pinnedGoal"][:120]
            elif isinstance(client_state, dict):
                # Without a persisted server state, a client may only strengthen lock (True),
                # NEVER pass dispatchLocked=False to skip scanning earlier turns in messages.
                prior_seed: dict[str, Any] = {
                    "constraints": list(client_state.get("constraints") or [])[:24],
                    "pinnedGoal": str(client_state.get("pinnedGoal") or "")[:120],
                }
                if client_state.get("dispatchLocked") is True:
                    prior_seed["dispatchLocked"] = True
                if prior_seed["constraints"] or prior_seed["pinnedGoal"] or prior_seed.get("dispatchLocked"):
                    effective_prior = prior_seed

            folded = advance_discussion_state(effective_prior, messages)
            next_seq = prev_seq + 1
            next_tref = tref or prev_tref
            next_explicit = 1 if (explicit_flag or prev_explicit) else 0
            conn.execute(
                "INSERT INTO discussion_states(project_id, discussion_id, task_ref, is_explicit, state_seq, state_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(project_id, discussion_id) DO UPDATE SET "
                "task_ref=excluded.task_ref, is_explicit=excluded.is_explicit, "
                "state_seq=excluded.state_seq, state_json=excluded.state_json, updated_at=excluded.updated_at",
                (pid, did, next_tref, next_explicit, next_seq, _json_dumps(folded), now),
            )
            return next_seq, effective_prior, folded, prev_locked

    def finalize_discussion_state(
        self,
        *,
        project_id: str,
        task_ref: str,
        discussion_id: str,
        ingress_seq: int,
        folded_state: dict[str, Any],
        has_explicit_disc_id: bool = False,
    ) -> tuple[int, dict[str, Any], bool]:
        """Reconcile against any newer concurrent turn so stale replies never overwrite newer lock state."""
        from .store import StoreError, _json_loads
        pid = str(project_id or "proj-default").strip() or "proj-default"
        did = str(discussion_id or "").strip()
        with self._read() as conn:
            if has_explicit_disc_id and did:
                owner = conn.execute(
                    "SELECT project_id FROM discussion_states WHERE discussion_id = ? AND is_explicit = 1 LIMIT 1",
                    (did,),
                ).fetchone()
                if owner and str(owner["project_id"]) != pid:
                    raise StoreError("project_id_mismatch", "讨论标识与所属项目不匹配", status=409)
            row = conn.execute(
                "SELECT state_seq, state_json FROM discussion_states "
                "WHERE project_id = ? AND discussion_id = ?",
                (pid, did),
            ).fetchone()
            if row and int(row["state_seq"]) > int(ingress_seq):
                cur_state = _json_loads(row["state_json"], folded_state)
                if not isinstance(cur_state, dict):
                    cur_state = dict(folded_state)
                return int(row["state_seq"]), cur_state, True
            return int(ingress_seq), dict(folded_state), False

    def has_discussion_state(self, project_id: str, discussion_id: str) -> bool:
        """Return True if (project_id, discussion_id) has a persisted row in discussion_states."""
        pid = str(project_id or "").strip()
        did = str(discussion_id or "").strip()
        if not pid or not did:
            return False
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM discussion_states WHERE project_id = ? AND discussion_id = ? LIMIT 1",
                (pid, did),
            ).fetchone()
            return row is not None

    def resolve_explicit_discussion_owner(self, discussion_id: str) -> str:
        """Return the globally unique owning project_id when discussion_id has exactly ONE row
        in discussion_states and that row is explicit (is_explicit=1). Returns '' whenever the ID
        is implicit, unknown, or shared across multiple projects (mixed implicit/explicit)."""
        did = str(discussion_id or "").strip()
        if not did:
            return ""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT project_id, is_explicit FROM discussion_states WHERE discussion_id = ? LIMIT 2",
                (did,),
            ).fetchall()
            if len(rows) == 1 and int(rows[0]["is_explicit"] or 0) == 1:
                return str(rows[0]["project_id"] or "")
            return ""

    def _assert_discussion_unlocked_conn(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        discussion_ids: Iterable[str],
        *,
        expected_state_seq: int | None = None,
    ) -> None:
        from .store import StoreError, _json_loads
        pid = str(project_id or "proj-default").strip() or "proj-default"
        clean_ids = list(dict.fromkeys(str(d or "").strip() for d in discussion_ids if str(d or "").strip()))
        if not clean_ids:
            return
        primary_did = clean_ids[0]
        for did in clean_ids:
            foreign = conn.execute(
                "SELECT project_id FROM discussion_states "
                "WHERE discussion_id = ? AND is_explicit = 1 AND project_id != ? LIMIT 1",
                (did, pid),
            ).fetchone()
            if foreign:
                raise StoreError("project_id_mismatch", "讨论标识与所属项目不匹配", status=409)
            row = conn.execute(
                "SELECT state_seq, state_json FROM discussion_states WHERE project_id = ? AND discussion_id = ?",
                (pid, did),
            ).fetchone()
            if row:
                st = _json_loads(row["state_json"], {})
                if isinstance(st, dict) and st.get("dispatchLocked") is True:
                    raise StoreError(
                        "discussion_dispatch_locked",
                        "当前讨论已锁定暂不派工，请先在讨论中解除限制后再提交",
                        status=409,
                        details={"discussionId": did},
                    )
                if expected_state_seq is not None and did == primary_did:
                    cur_seq = int(row["state_seq"])
                    if cur_seq != int(expected_state_seq):
                        raise StoreError(
                            "discussion_state_stale",
                            "讨论已有较新轮次或约束更新，请基于最新讨论回复重新派工",
                            status=409,
                            details={
                                "discussionId": did,
                                "expectedStateSeq": int(expected_state_seq),
                                "currentStateSeq": cur_seq,
                            },
                        )
            elif expected_state_seq is not None and did == primary_did:
                raise StoreError(
                    "discussion_state_stale",
                    "未找到对应的来源讨论状态，请基于最新讨论回复重新派工",
                    status=409,
                    details={
                        "discussionId": did,
                        "expectedStateSeq": int(expected_state_seq),
                        "currentStateSeq": 0,
                    },
                )

    def assert_discussion_unlocked(
        self,
        project_id: str,
        discussion_ids: Iterable[str],
        *,
        expected_state_seq: int | None = None,
    ) -> None:
        """Fail closed if any referenced discussion belongs to another project, is locked, or is stale."""
        clean_ids = [str(d or "").strip() for d in discussion_ids if str(d or "").strip()]
        if not clean_ids:
            return
        with self._read() as conn:
            self._assert_discussion_unlocked_conn(
                conn, project_id, clean_ids, expected_state_seq=expected_state_seq,
            )

    def list_discussion_states(self, *, project_id: str = "", limit: int = 100) -> list[dict[str, Any]]:
        from .store import _json_loads
        pid = str(project_id or "").strip()
        with self._read() as conn:
            if pid:
                rows = conn.execute(
                    "SELECT project_id, task_ref, discussion_id, state_seq, state_json "
                    "FROM discussion_states WHERE project_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (pid, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT project_id, task_ref, discussion_id, state_seq, state_json "
                    "FROM discussion_states ORDER BY updated_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                st = _json_loads(r["state_json"], {})
                if not isinstance(st, dict):
                    continue
                did = str(r["discussion_id"])
                seq = int(r["state_seq"])
                out.append({
                    "projectId": str(r["project_id"]),
                    "taskId": str(r["task_ref"]),
                    "discussionId": did,
                    "stateSeq": seq,
                    "discussionState": {**st, "discussionId": did, "stateSeq": seq},
                })
            return out

    # ── Blueprints (Auto-Complexity Lead Blueprint Persistence & Locking) ──────

    def save_blueprint(self, blueprint: dict[str, Any]) -> dict[str, Any]:
        from .store import StoreError, _json_dumps, utcnow
        bp_id = str(blueprint.get("blueprintId") or "").strip()
        pid = str(blueprint.get("projectId") or "proj-default").strip() or "proj-default"
        rev = int(blueprint.get("revision") or 1)
        digest = str(blueprint.get("blueprintDigest") or "").strip()
        if not bp_id or not digest:
            raise StoreError("invalid_blueprint", "蓝图缺少必要标识或摘要", status=400)
        now = utcnow()
        payload = _json_dumps(blueprint)
        with self._tx() as (conn, _):
            conn.execute(
                "INSERT INTO blueprints(blueprint_id, project_id, revision, blueprint_digest, blueprint_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(blueprint_id) DO UPDATE SET "
                "project_id=excluded.project_id, revision=excluded.revision, "
                "blueprint_digest=excluded.blueprint_digest, blueprint_json=excluded.blueprint_json, "
                "updated_at=excluded.updated_at",
                (bp_id, pid, rev, digest, payload, now, now),
            )
        return dict(blueprint)

    def get_blueprint(self, blueprint_id: str) -> dict[str, Any] | None:
        from .store import _json_loads
        bp_id = str(blueprint_id or "").strip()
        if not bp_id:
            return None
        with self._read() as conn:
            row = conn.execute(
                "SELECT blueprint_json FROM blueprints WHERE blueprint_id = ?",
                (bp_id,),
            ).fetchone()
            if not row:
                return None
            obj = _json_loads(row["blueprint_json"], None)
            return obj if isinstance(obj, dict) else None

    def revise_blueprint_atomic(
        self,
        blueprint_id: str,
        *,
        expected_revision: int,
        updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Atomically read, validate expected_revision, apply updater, and persist in one SQLite TX."""
        from .store import StoreError, _json_dumps, _json_loads, utcnow
        bp_id = str(blueprint_id or "").strip()
        if not bp_id:
            raise StoreError("blueprint_not_found", "未找到蓝图", status=404)
        now = utcnow()
        with self._tx() as (conn, _):
            row = conn.execute(
                "SELECT project_id, revision, blueprint_json, committed_task_ref FROM blueprints WHERE blueprint_id = ?",
                (bp_id,),
            ).fetchone()
            if not row:
                raise StoreError("blueprint_not_found", f"未找到蓝图: {bp_id}", status=404)
            if str(row["committed_task_ref"] or "").strip():
                raise StoreError(
                    "blueprint_already_submitted",
                    "该蓝图已提交执行，无法再修改",
                    status=409,
                    details={"taskRef": str(row["committed_task_ref"]), "currentRevision": int(row["revision"])},
                )
            cur_rev = int(row["revision"])
            if type(expected_revision) is not int or expected_revision != cur_rev:
                raise StoreError(
                    "blueprint_revision_conflict",
                    "蓝图版本已更新，请刷新后再调整",
                    status=409,
                    details={"currentRevision": cur_rev, "expectedRevision": expected_revision},
                )
            cur_bp = _json_loads(row["blueprint_json"], None)
            if not isinstance(cur_bp, dict):
                raise StoreError("invalid_blueprint", "蓝图记录损坏", status=500)
            updated = updater(cur_bp)
            new_rev = int(updated.get("revision") or (cur_rev + 1))
            new_digest = str(updated.get("blueprintDigest") or "").strip()
            if not new_digest:
                raise StoreError("invalid_blueprint", "蓝图更新后缺少摘要", status=500)
            cur = conn.execute(
                "UPDATE blueprints SET revision = ?, blueprint_digest = ?, blueprint_json = ?, updated_at = ? "
                "WHERE blueprint_id = ? AND revision = ? AND committed_task_ref = ''",
                (new_rev, new_digest, _json_dumps(updated), now, bp_id, cur_rev),
            )
            if cur.rowcount != 1:
                raise StoreError(
                    "blueprint_revision_conflict",
                    "蓝图并发更新冲突，请重试",
                    status=409,
                    details={"currentRevision": cur_rev},
                )
            return dict(updated)

    def _assert_blueprint_matches_conn(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str,
        blueprint_id: str,
        expected_revision: int,
        blueprint_digest: str,
    ) -> dict[str, Any]:
        from .store import StoreError, _json_loads
        bp_id = str(blueprint_id or "").strip()
        row = conn.execute(
            "SELECT project_id, revision, blueprint_digest, blueprint_json, committed_task_ref FROM blueprints WHERE blueprint_id = ?",
            (bp_id,),
        ).fetchone()
        if not row:
            raise StoreError("blueprint_not_found", f"未找到蓝图: {bp_id}", status=404)
        if str(row["project_id"]) != str(project_id):
            raise StoreError("project_id_mismatch", "蓝图与所属项目不匹配", status=409)
        if str(row["committed_task_ref"] or "").strip():
            raise StoreError(
                "blueprint_already_submitted",
                "该蓝图已提交，请勿重复使用同一蓝图",
                status=409,
                details={"taskRef": str(row["committed_task_ref"]), "currentRevision": int(row["revision"])},
            )
        cur_rev = int(row["revision"])
        cur_digest = str(row["blueprint_digest"] or "").strip().lower()
        if type(expected_revision) is not int or expected_revision != cur_rev or str(blueprint_digest or "").strip().lower() != cur_digest:
            raise StoreError(
                "blueprint_revision_conflict",
                "蓝图已有更新或摘要不匹配，请重新核对后提交",
                status=409,
                details={"currentRevision": cur_rev, "expectedRevision": expected_revision},
            )
        obj = _json_loads(row["blueprint_json"], None)
        if not isinstance(obj, dict):
            raise StoreError("invalid_blueprint", "蓝图记录损坏", status=500)
        return obj

    def get_run_by_request_id(self, request_id: str) -> dict[str, Any] | None:
        from .store import _json_loads
        req_id = str(request_id or "").strip()
        if not req_id:
            return None
        with self._read() as conn:
            row = conn.execute(
                "SELECT task_ref, project_id, spec_json FROM runs WHERE request_id = ?",
                (req_id,),
            ).fetchone()
            if not row:
                return None
            detail = self._project_run_detail_conn(conn, row["task_ref"])
            return {
                "taskRef": row["task_ref"],
                "projectId": row["project_id"],
                "spec": _json_loads(row["spec_json"], {}),
                "detail": detail,
            }
