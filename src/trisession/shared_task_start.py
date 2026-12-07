"""Durable High IL task start and its task-scoped work authorization."""
from __future__ import annotations

import hmac
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import time
import unicodedata

from .core import TERMINAL_TASK_STATES, DomainError, EXIT_BLOCKED, canonical, canonical_identity, digest, parse_timestamp, utcnow
from .dispatch_spec import (
    MAX_DISPATCH_TEXT, POOL_FIELDS, DispatchSpecError, normalize_dispatch_pool, normalize_exclusive_path, overlap_details,
)

ROLES = ("dsh", "opencode", "kimiwork", "kimicode", "antigravity")
MANUAL_ROLES = ("kimiwork", "kimicode", "antigravity")
LEAD_CONTROLLERS = ("codex", "antigravity")
BLUEPRINT_FIELDS = {"blueprintId", "blueprintDigest", "revision", "expectedRevision", "workflow"}
EXECUTION_MODE_ROLES = frozenset(("codex", "dsh", "opencode", "kimicode", "antigravity", "zcode"))
DRAFT_OPTIONS = {"baseCommit", "projectWorkspace", "goal", "taskKind", "exclusivePaths", "leadRole", "projectId", "modelOverrides", "effortOverrides",
                 "executionModes", "expectedApprovalPolicy", "readonlyMounts", *BLUEPRINT_FIELDS, *POOL_FIELDS}
SCOPED_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
TOOLS = ("trisession_claim_task", "trisession_submit_result")
DRAFT_ID = re.compile(r"start-[A-Fa-f0-9]{32}")
DRAFT_SECONDS = 600
MAX_CONCURRENT_ACTIVE_TASKS = 4
MAX_PENDING_DRAFTS = 16
APPROVAL_POLICIES = ("strict", "default", "auto", "turbo")
_DRAFT_COLUMNS = "request_id,args_sha,card_json,desktop_session,expires_at,state,task_id"
_DRAFT_SCHEMA = (
    "request_id TEXT PRIMARY KEY, args_sha TEXT NOT NULL, card_json TEXT NOT NULL, "
    "desktop_session INTEGER NOT NULL, expires_at REAL NOT NULL, "
    "state TEXT NOT NULL CHECK(state IN ('pending','queued','rejected','committed','stale','cancelled')), "
    "task_id TEXT UNIQUE"
)


def approval_policy(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_approval_policy'").fetchone():
        return "auto"
    row = conn.execute("SELECT policy FROM shared_approval_policy WHERE id=1").fetchone()
    if row is None:
        return "auto"
    if row[0] not in APPROVAL_POLICIES:
        raise _denied("approval_policy_invalid")
    return row[0]


def set_approval_policy(conn, policy):
    if policy not in APPROVAL_POLICIES:
        raise _denied("approval_policy_invalid")
    conn.execute("CREATE TABLE IF NOT EXISTS shared_approval_policy (id INTEGER PRIMARY KEY CHECK(id=1), "
                 "policy TEXT NOT NULL CHECK(policy IN ('strict','default','auto','turbo')))")
    conn.execute("INSERT INTO shared_approval_policy VALUES (1,?) "
                 "ON CONFLICT(id) DO UPDATE SET policy=excluded.policy", (policy,))


def ensure_tables(conn):
    from .shared_pilot_steps import ensure_tables as ensure_steps

    ensure_steps(conn)
    schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='shared_task_drafts' AND type='table'").fetchone()
    if schema is None:
        conn.execute(f"CREATE TABLE shared_task_drafts ({_DRAFT_SCHEMA})")
    elif "'queued'" not in schema[0] or "'cancelled'" not in schema[0]:
        conn.execute("SAVEPOINT queue_schema")
        try:
            conn.execute(f"CREATE TABLE shared_task_drafts_v3 ({_DRAFT_SCHEMA})")
            conn.execute(f"INSERT INTO shared_task_drafts_v3 ({_DRAFT_COLUMNS}) "
                         f"SELECT {_DRAFT_COLUMNS} FROM shared_task_drafts")
            conn.execute("DROP TABLE shared_task_drafts")
            conn.execute("ALTER TABLE shared_task_drafts_v3 RENAME TO shared_task_drafts")
        except Exception:
            conn.execute("ROLLBACK TO queue_schema")
            conn.execute("RELEASE queue_schema")
            raise
        conn.execute("RELEASE queue_schema")
    conn.execute("CREATE TABLE IF NOT EXISTS shared_task_queue ("
                 "seq INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL UNIQUE, "
                 "approved_by_sid TEXT NOT NULL, displayed_digest TEXT NOT NULL, "
                 "plan_digest TEXT NOT NULL, environment_digest TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS shared_blueprint_revisions ("
                 "desktop_session INTEGER NOT NULL,project_id TEXT NOT NULL,blueprint_id TEXT NOT NULL,"
                 "revision INTEGER NOT NULL,digest TEXT NOT NULL,request_id TEXT,"
                 "PRIMARY KEY(desktop_session,project_id,blueprint_id))")
    conn.execute("CREATE TABLE IF NOT EXISTS task_preauthorizations ("
                 "task_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, deployment_id TEXT NOT NULL, "
                 "ledger_id TEXT NOT NULL, plan_version INTEGER NOT NULL, plan_digest TEXT NOT NULL, "
                 "control_generation INTEGER NOT NULL, approved_by_sid TEXT NOT NULL, "
                 "roles_json TEXT NOT NULL, tools_json TEXT NOT NULL, "
                 "max_attempts_per_role INTEGER NOT NULL CHECK(max_attempts_per_role=1), "
                 "revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)))")
    if "displayed_digest" not in {col[1] for col in conn.execute("PRAGMA table_info(task_preauthorizations)")}:
        conn.execute("ALTER TABLE task_preauthorizations ADD COLUMN displayed_digest TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE TABLE IF NOT EXISTS task_policy_uses ("
                 "task_id TEXT NOT NULL, role TEXT NOT NULL, tool TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE, "
                 "approval_mode TEXT NOT NULL DEFAULT 'policy_preauthorized' "
                 "CHECK(approval_mode IN ('policy_preauthorized','human_confirmed')), "
                 "PRIMARY KEY(task_id,role,tool))")
    if "approval_mode" not in {col[1] for col in conn.execute("PRAGMA table_info(task_policy_uses)")}:
        conn.execute("ALTER TABLE task_policy_uses ADD COLUMN approval_mode TEXT NOT NULL DEFAULT 'policy_preauthorized' "
                     "CHECK(approval_mode IN ('policy_preauthorized','human_confirmed'))")


class _TaskStartError(DomainError):
    def __init__(self, code, details):
        super().__init__(code, "任务起跑草案或预授权校验失败", exit_code=EXIT_BLOCKED)
        self.details = details

    def as_dict(self):
        return {**super().as_dict(), **self.details}


def _denied(code="task_start_scope_denied", **details):
    return _TaskStartError(code, details)


def _text(value, limit, *, empty=False):
    if (not isinstance(value, str) or len(value) > limit or (not empty and not value.strip())
            or any(unicodedata.category(ch).startswith("C") and ch != "\n" for ch in value)):
        raise _denied("bad_task_draft")
    return value.strip()


def _execution_scope(draft):
    scope = draft["scope"]
    goal = draft.get("goal")
    if not goal or goal == scope:
        return scope
    return f"目标\n{goal}\n\n范围\n{scope}"


def enabled(service, deployment):
    return (getattr(service, "_production_mode", False) and service._shared_ledger_test
            and deployment.get("production_task_preauth") is True
            and service._approval_deployment_matches(deployment))


def execution_roles(plan, *, include_codex=False, lead_role="codex"):
    participants = {row["participant"] for row in plan if row["write_scope"] != "scope:readonly"}
    workers = tuple(role for role in (*ROLES, "zcode") if role != lead_role and role in participants)
    return (*workers, "codex") if include_codex and "codex" in participants else workers


def card_execution_roles(card):
    draft = card["draft"]
    if "cards" in draft:
        return tuple(sorted(draft["executionModes"]))
    return execution_roles(draft["plan"], include_codex=card.get("codexWorker") is True,
                           lead_role=draft.get("leadRole", "codex"))


def execution_capabilities(service, role, policy, *, binding=None, read_store=None):
    from .headless_coordinator import runner_online

    if binding is None:
        binding = service.binding(role) or {}
    checked = _binding_fresh(binding)
    until = parse_timestamp(str(binding.get("valid_until") or ""))
    checked = checked and (until is None or until > datetime.now(timezone.utc))
    try:
        evidence = json.loads(binding.get("evidence_json") or "{}")
    except (TypeError, ValueError):
        evidence = None
    method = evidence.get("method") if isinstance(evidence, dict) else None
    native_method = {
        "dsh": "tls13-pinned-dsh-health",
        "opencode": "protected-opencode-health-callback",
        "kimicode": "protected-original-session-hook",
        "antigravity": "protected-original-session-hook",
    }.get(role)
    desktop = bool(checked and native_method and native_method == method and (
        (role == "opencode" and service._opencode_matches(binding, read_store=read_store))
        or (role == "dsh" and binding.get("harness") == "dsh" and service._uses_mcp_dispatch(binding))
        or (role in MANUAL_ROLES and service._manual_runtime_for(role) is not None)
    ))
    cli = bool(checked and policy != "strict" and role in getattr(service, "_headless_runner_roles", ())
               and runner_online(service, role))
    return {"cliReady": cli, "desktopReady": desktop}


def frozen_execution_modes(card):
    return card.get("draft", {}).get("executionModes", card.get("executionModes", {}))


def _check_execution_modes(service, draft, workers, policy):
    if "executionModes" not in draft:
        return
    modes = draft["executionModes"]
    overrides = draft.get("modelOverrides") or {}
    if (not isinstance(modes, dict) or modes.keys() != set(workers) & EXECUTION_MODE_ROLES
            or any(mode not in ("cli", "desktop") for mode in modes.values())
            or any(modes.get(role) != "cli" for role in overrides)):
        raise _denied("bad_execution_mode")
    for role, mode in modes.items():
        if not execution_capabilities(service, role, policy)[mode + "Ready"]:
            raise _denied(mode + "_execution_unavailable")


def _blueprint_key(request, session):
    for key in ("projectId", "blueprintId"):
        if not isinstance(request.get(key), str) or not SCOPED_ID.fullmatch(request[key]):
            raise _denied("bad_task_draft")
    if (type(request.get("revision")) is not int or not 1 <= request["revision"] <= 2147483647
            or type(request.get("expectedRevision")) is not int
            or not isinstance(request.get("blueprintDigest"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", request["blueprintDigest"])):
        raise _denied("bad_task_draft")
    return session, request["projectId"], request["blueprintId"]


def register_blueprint_revision(service, request, session):
    if set(request) != {"op", "projectId", "blueprintId", "expectedRevision", "revision", "blueprintDigest"}:
        raise _denied("bad_task_draft")
    key = _blueprint_key(request, session)
    revision, bp_digest = request["revision"], request["blueprintDigest"]
    if request["expectedRevision"] != revision - 1:
        raise _denied("blueprint_revision_conflict")
    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_tables(conn)
        row = conn.execute("SELECT revision,digest,request_id FROM shared_blueprint_revisions "
                           "WHERE desktop_session=? AND project_id=? AND blueprint_id=?", key).fetchone()
        if not row or tuple(row[:2]) != (revision, bp_digest):
            if (row[0] if row else 0) != revision - 1:
                raise _denied("blueprint_revision_conflict")
            if row and row[2]:
                conn.execute("UPDATE shared_task_drafts SET state='stale' WHERE request_id=? "
                             "AND state IN ('pending','queued')", (row[2],))
                conn.execute("DELETE FROM shared_task_queue WHERE request_id=?", (row[2],))
            conn.execute("INSERT INTO shared_blueprint_revisions VALUES (?,?,?,?,?,NULL) "
                         "ON CONFLICT(desktop_session,project_id,blueprint_id) DO UPDATE SET "
                         "revision=excluded.revision,digest=excluded.digest,request_id=NULL",
                         (*key, revision, bp_digest))
        conn.execute("COMMIT")
    return {"ok": True, "revision": revision, "blueprintDigest": bp_digest}


def _require_blueprint_revision(conn, draft, session, request_id):
    if "blueprintDigest" not in draft:
        return
    key = _blueprint_key(draft, session)
    row = conn.execute("SELECT revision,digest,request_id FROM shared_blueprint_revisions "
                       "WHERE desktop_session=? AND project_id=? AND blueprint_id=?", key).fetchone()
    if (not row or tuple(row[:2]) != (draft["revision"], draft["blueprintDigest"])
            or row[2] not in (None, request_id)):
        raise _denied("blueprint_revision_conflict")


def _blueprint_fields(request, clean_plan, clean_ep):
    from .lead_router import compute_blueprint_digest

    if not BLUEPRINT_FIELDS.intersection(request):
        return {}
    if not BLUEPRINT_FIELDS.union({"projectId", "baseCommit"}) <= set(request):
        raise _denied("bad_task_draft")
    _blueprint_key(request, None)
    if request["revision"] != request["expectedRevision"]:
        raise _denied("blueprint_revision_conflict")
    workflow = request["workflow"]
    required = {"complexityTier", "strategyId", "gates", "maxReviewRounds"}
    if (not isinstance(workflow, dict) or not required <= workflow.keys() <= required | {"stages"}
            or workflow["complexityTier"] not in ("L0", "L1", "L2") or workflow["strategyId"] not in ("multi", "dual")
            or type(workflow["maxReviewRounds"]) is not int or workflow["maxReviewRounds"] != 2
            or ("stages" in workflow and workflow["stages"] != [f"S{i}" for i in range(7)])):
        raise _denied("bad_task_draft")
    gates = workflow["gates"]
    if (not isinstance(gates, dict) or set(gates) != {"gate1", "gate2", "gate3", "gate4"}
            or any(type(v) is not bool for v in gates.values()) or not gates["gate1"] or not gates["gate4"]):
        raise _denied("bad_task_draft")
    material = {**request, **workflow, "plan": clean_plan, "exclusivePaths": clean_ep}
    if compute_blueprint_digest(material) != request["blueprintDigest"]:
        raise _denied("blueprint_revision_conflict")
    return {key: request[key] for key in BLUEPRINT_FIELDS}


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def queue_projection(conn, session):
    """Expose only the requesting desktop's draft counts."""
    if not _has_table(conn, "shared_task_drafts"):
        return {"pendingCount": 0, "queuedCount": 0}
    pending_count, queued_count = conn.execute(
        "SELECT count(CASE WHEN state='pending' AND expires_at>? THEN 1 END), "
        "count(CASE WHEN state='queued' THEN 1 END) FROM shared_task_drafts WHERE desktop_session=?",
        (time.time(), session)).fetchone()
    return {"pendingCount": pending_count, "queuedCount": queued_count}


def _active_task(conn):
    return conn.execute(f"SELECT 1 FROM tasks WHERE status NOT IN {TERMINAL_TASK_STATES} LIMIT 1").fetchone()


def active_parent_tasks(conn):
    pool = _has_table(conn, "dispatch_pool_runs")
    return conn.execute(
        "SELECT t.* FROM tasks t "
        f"WHERE t.source='real' AND t.status NOT IN {TERMINAL_TASK_STATES} "
        + ("AND NOT EXISTS (SELECT 1 FROM dispatch_pool_runs r WHERE r.execution_task_id=t.task_id) " if pool else "")
        + "ORDER BY t.created_at,t.task_id"
    ).fetchall()


def _write_claims(card):
    draft = card["draft"]
    if "cards" in draft:
        return [(path, item["cardId"]) for item in draft["cards"] for path in item["paths"]]
    workers = set(card_execution_roles(card))
    return [(path, "") for row in draft["plan"] if row["participant"] in workers
            for path in (row.get("exclusive_paths") or ["*"])]


def _workspace_parts(deployment, card):
    raw = card["draft"].get("projectWorkspace")
    if raw:
        # Keep the signed physical path even if an external junction moves.
        return tuple(part.casefold() for part in Path(raw).parts)
    default_root = (deployment.get("attempt_worktree") or {}).get("main_repo")
    if default_root:
        try:
            # Older deployments can spell the protected default root with a short name.
            return tuple(part.casefold() for part in Path(default_root).resolve(strict=True).parts)
        except (OSError, ValueError, RuntimeError):
            pass
    return ()


def _workspace_prefixes(left, right):
    # When a legacy deployment omitted its default root, treat it conservatively.
    if not left or not right:
        return "", ""
    if left[:len(right)] == right:
        return "/".join(left[len(right):]), ""
    if right[:len(left)] == left:
        return "", "/".join(right[len(left):])
    return None


def validate_start_scope(conn, deployment, card, request_id, *, created_task_id=None,
                         include_pending=True, legacy_queue=False):
    """Check the frozen request under the same ledger lock used to reserve its writing scope."""
    from .snapshot import _public_ref

    active = [row for row in active_parent_tasks(conn) if row["task_id"] != created_task_id]
    counts = {"activeTaskCount": len(active), "maxActiveTasks": MAX_CONCURRENT_ACTIVE_TASKS}
    if len(active) >= MAX_CONCURRENT_ACTIVE_TASKS:
        raise _denied("max_active_tasks_reached", details=counts)
    candidates = []
    for row in active:
        other = approved_card(conn, row["task_id"])
        if other is None:
            plan = json.loads(row["plan_json"])
            other = {"draft": {"plan": plan}, "codexWorker": any(
                row["participant"] == "codex" and (len(plan) == 1 or row["write_scope"] == "scope:branch")
                for row in plan
            )}
            other_writes = _write_claims(other) or [("*", "")]
        else:
            other_writes = _write_claims(other)
        candidates.append(("active_task", _public_ref("TASK", row["task_id"]), other, other_writes))
    if _has_table(conn, "shared_task_drafts"):
        for ref, raw, args_sha, state in conn.execute(
            "SELECT request_id,card_json,args_sha,state FROM shared_task_drafts WHERE request_id<>? AND "
            "(state='queued' OR (state='pending' AND expires_at>?)) ORDER BY expires_at,request_id",
            (request_id, time.time()),
        ):
            # Historic approvals keep FIFO priority over later reservations.
            if legacy_queue or (state == "pending" and not include_pending):
                continue
            other = _verified_card(raw, args_sha)
            candidates.append(("queued_draft" if state == "queued" else "pending_draft", ref,
                               other, _write_claims(other)))
    writes = _write_claims(card)
    workspace = _workspace_parts(deployment, card)
    modes = frozen_execution_modes(card)
    desktop = {role for role in card_execution_roles(card) if modes.get(role) != "cli"}
    conflicts = []
    busy = None
    for kind, ref, other, other_writes in candidates:
        other_modes = frozen_execution_modes(other)
        if busy is None:
            busy_role = next((r for r in card_execution_roles(other) if r in desktop and other_modes.get(r) != "cli"), None)
            if busy_role:
                busy = {"busyRole": busy_role, "conflictRef": ref}
        prefixes = _workspace_prefixes(workspace, _workspace_parts(deployment, other))
        if prefixes is None:
            continue
        conflicts.extend(overlap_details(writes, other_writes, kind=kind, ref=ref,
                                         left_prefix=prefixes[0], right_prefix=prefixes[1]))
        if len(conflicts) >= 16:
            break
    if conflicts:
        conflicts = conflicts[:16]
        raise _denied("active_write_paths_conflict", details={
            **counts, "conflicts": conflicts,
            "conflictingPaths": list(dict.fromkeys(item["path"] for item in conflicts)),
            "conflictingTaskRefs": list(dict.fromkeys(item["conflictRef"] for item in conflicts)),
        })
    if busy:
        raise _denied("desktop_role_busy", details=busy)


def _can_start(service, conn):
    if _active_task(conn):
        return False
    try:
        return not service._unconfirmed_write_locks(conn_override=conn)
    except DomainError as exc:
        if exc.code == "write_lock_unreadable":
            return False
        raise


def start_will_queue(service, conn):
    if getattr(service, "_production_mode", False):
        return False
    if (_has_table(conn, "shared_task_drafts")
            and conn.execute("SELECT 1 FROM shared_task_drafts WHERE state='queued' LIMIT 1").fetchone()):
        return True
    return not _can_start(service, conn)


def _queue_position(conn, request_id):
    row = conn.execute("SELECT seq FROM shared_task_queue WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        raise _denied("task_queue_invalid")
    return conn.execute("SELECT count(*) FROM shared_task_queue WHERE seq<=?", (row[0],)).fetchone()[0]


def _reply(conn, request_id, row):
    expiry, state, task_id = row
    if state == "pending" and expiry <= time.time():
        state = "expired"
    result = {"ok": True, "requestId": request_id, "state": state}
    if task_id:
        result["taskId"] = task_id
    if state == "queued":
        result["position"] = _queue_position(conn, request_id)
    return result


def propose(service, deployment, request, session):
    validate_only = request.get("validate_only", False)
    if type(validate_only) is not bool:
        raise _denied("bad_task_draft")
    if "validate_only" in request:
        request = {key: value for key, value in request.items() if key != "validate_only"}
    required = {"op", "request_id", "title", "scope", "plan"}
    lead = request.get("leadRole", "codex")
    upgraded = bool(set(request) & (DRAFT_OPTIONS - {"baseCommit", "taskKind", "exclusivePaths"}))
    codex_headless = "codex" in getattr(service, "_headless_runner_roles", ())
    worker_roles = (*ROLES, "zcode") if service._zcode_registered() else ROLES
    allow_solo = (lead == "codex" and codex_headless or
                  "cards" in request and isinstance(lead, str)
                  and lead in getattr(service, "_headless_runner_roles", ()))
    min_plan = 1 if allow_solo else 2
    if (not required <= set(request) or not set(request) <= required | DRAFT_OPTIONS
            or not isinstance(request["request_id"], str) or not DRAFT_ID.fullmatch(request["request_id"])
            or lead not in LEAD_CONTROLLERS or not isinstance(request["plan"], dict) or lead not in request["plan"]
            or len(request["plan"]) < min_plan or not request["plan"].keys() <= {"codex", *worker_roles}):
        raise _denied("bad_task_draft")
    if "projectId" in request and (not isinstance(request["projectId"], str) or not SCOPED_ID.fullmatch(request["projectId"])):
        raise _denied("bad_task_draft")
    task_kind = request.get("taskKind", "standard")
    if task_kind not in ("standard", "bakeoff"):
        raise _denied("bad_task_draft")
    raw_ep = request.get("exclusivePaths")
    try:
        pool = normalize_dispatch_pool(request)
    except DispatchSpecError as exc:
        raise _denied(exc.code, **exc.details) from None
    if pool:
        candidates = {role for item in pool["cards"] for role in item["eligibleRoles"]}
        if pool["rescueByLead"]:
            candidates.add(lead)
        if (task_kind != "standard" or raw_ep != {}
                or not request.get("blueprintDigest") or not request.get("baseCommit")
                or request["plan"].keys() != candidates | {lead}
                or request.get("executionModes") != {target: "cli" for target in candidates}):
            raise _denied("bad_task_draft")
    clean_ep: dict[str, list[str]] = {}
    if raw_ep is not None:
        ep_allowed = set(request["plan"]) if codex_headless else (set(request["plan"]) - {"codex"})
        if not isinstance(raw_ep, dict) or not set(raw_ep) <= ep_allowed:
            raise _denied("bad_task_draft")
        owners = {}
        for ep_role, ep_list in raw_ep.items():
            if not isinstance(ep_list, list) or not 1 <= len(ep_list) <= 8:
                raise _denied("bad_task_draft")
            try:
                paths = list(dict.fromkeys(normalize_exclusive_path(p) for p in ep_list))
            except ValueError as exc:
                raise _denied(str(exc)) from None
            for path in paths:
                key = path.casefold()
                conflicts = overlap_details([(path, "")],
                                            [(prior, "") for prior, other in owners.values() if other != ep_role],
                                            kind="same_draft")
                if conflicts:
                    raise _denied("cli_write_paths_overlap", details={"conflicts": conflicts,
                                                                      "conflictingPaths": [path]})
                owners[key] = (path, ep_role)
            clean_ep[ep_role] = paths
    if lead == "antigravity" and lead in clean_ep:
        raise _denied("bad_task_draft")
    if task_kind == "bakeoff":
        from .lead_router import derive_bakeoff_authors

        worker_roles_in_plan = derive_bakeoff_authors(request["plan"], lead_role=lead, exclusive_paths=clean_ep)
        # Older Codex-led drafts can assign their controller an isolated worker slot.
        if lead == "codex" and "codex" in clean_ep:
            worker_roles_in_plan.append("codex")
        bakeoff_path_re = re.compile(r"^docs/proposals/bakeoff-([0-9a-f]{8})-([a-z0-9_-]+)\.md$")
        required_workers = set(request["plan"]) - {lead, "codex"}
        if len(worker_roles_in_plan) < 2 or set(clean_ep) != set(worker_roles_in_plan) or not required_workers <= set(clean_ep):
            raise _denied("bad_task_draft")
        round_hashes: set[str] = set()
        for ep_role in worker_roles_in_plan:
            role_paths = clean_ep[ep_role]
            if len(role_paths) != 1:
                raise _denied("bad_task_draft")
            m = bakeoff_path_re.fullmatch(role_paths[0])
            if m is None or m.group(2) != ep_role:
                raise _denied("bad_task_draft")
            round_hashes.add(m.group(1))
        if len(round_hashes) != 1:
            raise _denied("bad_task_draft")
    external = request.get("projectId", "proj-default") != "proj-default"
    if external:
        from .project_repository import ProjectRepositoryError, inspect_deployment_repository

        if not isinstance(request.get("projectWorkspace"), str) or not request.get("blueprintDigest") or not request.get("baseCommit"):
            raise _denied("project_repo_invalid")
        if not clean_ep and not pool:
            raise _denied("external_write_paths_required")
        try:
            physical, base_commit = inspect_deployment_repository(deployment, request["projectWorkspace"])
        except ProjectRepositoryError as exc:
            raise _denied(str(exc)) from None
        if physical != request["projectWorkspace"]:
            raise _denied("project_repo_invalid")
    else:
        if "projectWorkspace" in request:
            raise _denied("project_repo_invalid")
        base_commit = (deployment.get("attempt_worktree") or {}).get("pilot_base", "")
    if "baseCommit" in request and (not base_commit or request["baseCommit"] != base_commit):
        raise _denied("worktree_base_mismatch")
    title = _text(request["title"], 160)
    if isinstance(request["scope"], str) and len(request["scope"]) > MAX_DISPATCH_TEXT:
        raise _denied("scope_too_long_max_8000")
    scope = _text(request["scope"], MAX_DISPATCH_TEXT)
    plan_inputs = []
    for role in ("codex", *worker_roles):
        if role not in request["plan"]:
            continue
        item: dict[str, Any] = {
            "participant": role,
            "task_role": _text(request["plan"][role], 1200),
            "write_scope": "scope:merge" if role == lead else (
                "scope:readonly" if (role == "codex" or "blueprintDigest" in request) and role not in clean_ep
                else "scope:branch"),
        }
        if role in clean_ep:
            item["exclusive_paths"] = clean_ep[role]
        plan_inputs.append(item)
    plan = service.normalize_plan(plan_inputs)
    service._require_six_host_plan(plan, allow_subset=True, allow_codex_solo=codex_headless, lead_role=lead,
                                   allow_zcode=service._zcode_registered(), allow_pool_solo=bool(pool))
    role, generation = service._read_live_control_state()
    binding = service.binding(lead) or {}
    if not validate_only and (role != lead or service._controller_binding_problem(lead)[0]):
        raise _denied("controller_binding_required", requested=lead, current=role)
    summary: dict[str, Any] = {"title": title, "scope": scope, "plan": plan}
    if pool:
        summary.update(pool, baseCommit=base_commit)
    if external:
        summary.update(projectWorkspace=physical, baseCommit=base_commit)
    if "readonlyMounts" in request:
        from .dispatch_spec import normalize_readonly_mounts, paths_overlap

        if not external or not request.get("blueprintDigest"):
            raise _denied("invalid_readonly_mounts")
        try:
            mounts = normalize_readonly_mounts(request["readonlyMounts"], frozen=True)
        except ValueError as exc:
            raise _denied(str(exc)) from None
        write_paths = ([path for card in pool["cards"] for path in card["paths"]] if pool
                       else [path for paths in clean_ep.values() for path in paths])
        if any(paths_overlap(path, mount["target"])
               and (path.casefold() == mount["target"].casefold()
                    or path.casefold().startswith(mount["target"].casefold() + "/"))
               for path in write_paths for mount in mounts):
            raise _denied("readonly_mount_write_scope_conflict")
        summary["readonlyMounts"] = mounts
    if "goal" in request:
        if isinstance(request["goal"], str) and len(request["goal"]) > MAX_DISPATCH_TEXT:
            raise _denied("goal_too_long_max_8000")
        summary["goal"] = _text(request["goal"], MAX_DISPATCH_TEXT)
    if "modelOverrides" in request:
        overrides = request["modelOverrides"]
        if not isinstance(overrides, dict) or not overrides.keys() <= request["plan"].keys():
            raise _denied("bad_model_override")
        summary["modelOverrides"] = overrides
    if "effortOverrides" in request:
        efforts = request["effortOverrides"]
        if not isinstance(efforts, dict) or not efforts.keys() <= summary.get("modelOverrides", {}).keys():
            raise _denied("bad_model_override")
        if efforts:
            summary["effortOverrides"] = efforts
    summary.update({key: request[key] for key in ("projectId", "leadRole") if key in request})
    if "executionModes" in request:
        summary["executionModes"] = request["executionModes"]
    summary.update(_blueprint_fields(request, {p["participant"]: p["task_role"] for p in plan}, clean_ep))
    if task_kind == "bakeoff":
        summary["taskKind"] = "bakeoff"
    now = time.time()
    request_args = {key: value for key, value in request.items() if key != "op"}
    args_sha = digest(request_args if upgraded else summary)
    request_id = request["request_id"].lower()
    card = {"requestId": request_id, "taskId": request_id, "tool": "start_task",
            "host": "Team up", "sessionDigest": digest(["desktop", session]), "attempt": 0,
            "bindingGeneration": str(binding.get("generation", "")), "controlGeneration": generation,
            "deploymentId": deployment["deployment_id"], "ledgerId": deployment["ledger_instance_id"],
            "argsSha": args_sha, "expiresAt": now + DRAFT_SECONDS, "artifacts": [], "draft": summary}
    if base_commit:
        card["baseCommit"] = base_commit
    if external:
        card["projectWorkspace"] = physical
    if upgraded:
        card["requestArgs"] = request_args
    with service.store.connect() as conn:
        if validate_only:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
        else:
            conn.execute("BEGIN IMMEDIATE")
            ensure_tables(conn)
            _require_blueprint_revision(conn, summary, session, request_id)
        card["approvalPolicy"] = approval_policy(conn)
        if not validate_only and "expectedApprovalPolicy" in request and request["expectedApprovalPolicy"] != card["approvalPolicy"]:
            raise _denied("approval_mode_mismatch", requested=request["expectedApprovalPolicy"],
                          current=card["approvalPolicy"])
        if "zcode" in request["plan"]:
            if card["approvalPolicy"] == "strict" or not pool and "zcode" not in clean_ep:
                raise _denied("bad_task_draft")
            card["zcodePinDigest"] = digest(service._headless_zcode_pin)
        # The board automatically adds Codex as the summarizer of a multi-role
        # draft. A worker needs its own explicit path there (or a solo plan).
        if codex_headless and card["approvalPolicy"] != "strict" and (len(plan) == 1 or "codex" in clean_ep):
            card["codexWorker"] = True
        workers = card_execution_roles(card)
        if "executionModes" not in summary:
            # Persist defaults inside the displayed digest while keeping the legacy
            # request digest stable for replays of previously submitted draft IDs.
            configured_cli = getattr(service, "_headless_runner_roles", ())
            defaults = {role: ("cli" if role in configured_cli and card["approvalPolicy"] != "strict" else "desktop")
                        for role in workers if role in EXECUTION_MODE_ROLES}
            if defaults:
                card["executionModes"] = defaults
        previous = (conn.execute("SELECT args_sha,desktop_session,expires_at,state,task_id,card_json "
                                 "FROM shared_task_drafts WHERE request_id=?", (request_id,)).fetchone()
                    if _has_table(conn, "shared_task_drafts") else None)
        if previous:
            if previous[0] != args_sha or previous[1] != session:
                raise _denied("task_draft_changed")
            old = _verified_card(previous[5], previous[0])
            if (old["bindingGeneration"], old["controlGeneration"]) != (card["bindingGeneration"], generation):
                raise _denied("stale")
            if not validate_only:
                return _reply(conn, request_id, previous[2:5])
        if validate_only:
            validate_start_scope(conn, deployment, card, request_id,
                                 created_task_id=previous[4] if previous else None)
            return {"ok": True, "requestId": request_id, "state": "preview"}
        if not pool and not card.get("codexWorker") and (len(plan) == 1 or "codex" in clean_ep):
            raise _denied("bad_task_draft")
        if not workers:
            raise _denied("bad_task_draft")
        validate_start_scope(conn, deployment, card, request_id)
        _check_execution_modes(service, summary, workers, card["approvalPolicy"])
        from .headless_coordinator import registered_cli_identity

        cli_identities = {}
        for role, mode in frozen_execution_modes(card).items():
            if mode == "cli" and role in workers:
                identity = registered_cli_identity(service, role)
                if identity:
                    cli_identities[role] = identity
                elif getattr(service, "_headless_require_cli_identity", False):
                    raise _denied("headless_cli_identity_unverified")
        if cli_identities:
            card["cliExecutionIdentities"] = cli_identities
        if summary.get("modelOverrides"):
            from .model_probe import (
                ROLE_MODEL_CATALOG_ROLES, antigravity_variant_effort, validate_effort_override, validate_model_override,
            )
            from .headless_coordinator import (
                registered_model_efforts, registered_models, registered_zcode_selection_digest,
            )

            efforts = summary.get("effortOverrides", {})
            for target, model in summary["modelOverrides"].items():
                if (card["approvalPolicy"] == "strict" or target not in workers or target not in ROLE_MODEL_CATALOG_ROLES
                        or (target == "zcode" and target not in efforts)
                        or target not in getattr(service, "_headless_runner_roles", ())):
                    raise _denied("bad_model_override", role=target, field="modelOverrides")
                try:
                    validate_model_override(model, allowed_models=registered_models(service, target))
                except ValueError:
                    raise _denied("bad_model_override", role=target, field="modelOverrides") from None
                if target in efforts:
                    variant = antigravity_variant_effort(model) if target == "antigravity" else None
                    allowed = (variant,) if variant else registered_model_efforts(service, target).get(model, ())
                    try:
                        validate_effort_override(efforts[target], supported_efforts=allowed)
                    except ValueError:
                        raise _denied("bad_effort_override", role=target, field="effortOverrides") from None
                if target == "zcode":
                    selection_digest = registered_zcode_selection_digest(service)
                    if not isinstance(selection_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", selection_digest):
                        raise _denied("bad_model_override")
                    card["zcodeSelectionDigest"] = selection_digest
        card["displayedDigest"] = digest(card)
        count = conn.execute("SELECT count(*) FROM shared_task_drafts WHERE state='pending' AND expires_at>?",
                             (now,)).fetchone()[0]
        if count >= MAX_PENDING_DRAFTS:
            raise _denied("approval_queue_full")
        conn.execute("INSERT INTO shared_task_drafts VALUES (?,?,?,?,?,'pending',NULL)",
                     (card["requestId"], args_sha, canonical(card), session, card["expiresAt"]))
        if "blueprintDigest" in summary:
            conn.execute("UPDATE shared_blueprint_revisions SET request_id=? WHERE desktop_session=? "
                         "AND project_id=? AND blueprint_id=?", (request_id, *_blueprint_key(summary, session)))
        conn.execute("COMMIT")
    return {"ok": True, "requestId": card["requestId"], "state": "pending"}


def draft_status(service, request, session):
    include_project = request.get("include_project", False)
    include_retry = request.get("include_retry", False)
    expected = {"op", "request_id"}
    if include_project is True:
        expected.add("include_project")
    if include_retry is True and include_project is True:
        expected.add("include_retry")
    if (set(request) != expected or not isinstance(request["request_id"], str)
            or not DRAFT_ID.fullmatch(request["request_id"])):
        raise _denied("bad_task_draft")
    ref = request["request_id"].lower()
    with service.store.connect() as conn:
        exists = _has_table(conn, "shared_task_drafts")
        row = (conn.execute("SELECT expires_at,state,task_id,card_json,args_sha FROM shared_task_drafts "
                            "WHERE request_id=? AND desktop_session=?", (ref, session)).fetchone() if exists else None)
        if row is None:
            raise _denied("task_draft_not_found")
        result = _reply(conn, ref, row[:3])
        if include_project:
            try:
                frozen = _verified_card(row[3], row[4])
                draft = frozen.get("draft")
                project_id = draft.get("projectId", "proj-default") if isinstance(draft, dict) else None
            except DomainError:
                if row[1] != "stale" or not _has_table(conn, "approval_decision_history"):
                    raise
                history = conn.execute(
                    "SELECT project_id FROM approval_decision_history "
                    "WHERE kind='task' AND request_id=? AND desktop_session=? AND outcome='stale'", (ref, session),
                ).fetchone()
                project_id = history[0] if history else None
            if not isinstance(project_id, str) or not SCOPED_ID.fullmatch(project_id):
                raise _denied("task_draft_changed")
            result["projectId"] = project_id
        if result["state"] == "committed" and row[2]:
            card = approved_card(conn, row[2])
            if not card:
                raise _denied("task_preauthorization_required")
            workers = execution_roles(card["draft"]["plan"], lead_role=card["draft"].get("leadRole", "codex"),
                                      include_codex=card.get("codexWorker") is True)
            task = conn.execute("SELECT status FROM tasks WHERE task_id=? AND source='real'", (row[2],)).fetchone()
            if include_retry:
                result["retry"] = _retry_pool_draft(conn, row[2], task[0] if task else "", card["draft"])
            if task and task[0] == "accepted":
                result["taskAccepted"] = True
            elif task and task[0] == "cancelled":
                result["taskCancelled"] = True
            elif task and task[0] == "pool_closed":
                if "cards" in card["draft"]:
                    from .dispatch_pool import projection

                    pool = projection(conn, row[2], card["draft"])
                    result["taskFailure"] = "pool_partial_disallowed" if pool["passedCount"] else "all_cards_failed"
                else:
                    result["taskFailure"] = "all_workers_blocked"
            returned = [
                role for role, meta in conn.execute(
                    "SELECT b.role,a.worktree_json FROM branches b LEFT JOIN attempts a ON a.task_id=b.task_id "
                    "AND a.role=b.role AND a.attempt_no=b.current_attempt "
                    "WHERE b.task_id=? AND b.handback_state='final' ORDER BY b.role", (row[2],)
                ) if role in workers and (role != "codex" or json.loads(meta or "{}").get("execution_origin") == "headless_cli")
            ]
            if returned:
                result["returnedRoles"] = returned
        return result


def _retry_pool_draft(conn, task_id, status, approved):
    """Derive a new spec from the protected approved card and released red runs."""
    from . import dispatch_pool
    from .readable_diff import redact_secrets_only

    if status not in ("accepted", "pool_closed") or "cards" not in approved:
        return None
    pool = dispatch_pool.projection(conn, task_id, approved)
    if not pool["terminal"]:
        return None
    red = {card["cardId"]: card["reasonCode"] for card in pool["cards"]
           if card["state"] in ("failed_exhausted", "rescue_failed", "blocked_non_retryable")}
    cards = []
    for card in approved["cards"]:
        if card["cardId"] not in red:
            continue
        reason, _ = dispatch_pool._reason(red[card["cardId"]])
        suffix = "\n上轮失败：" + (reason or "执行待核")
        vcmd_tokens = [
            tok for cmd in (card.get("verifyCommands") or ())
            for tok in (cmd if isinstance(cmd, list) else [cmd])
        ]
        if any(value != redact_secrets_only(value) for value in [card["cardId"], *card["paths"], *vcmd_tokens]):
            raise _denied("retry_spec_unavailable")
        cards.append({**card, "title": redact_secrets_only(card["title"])[:160].rstrip(),
                      "summary": redact_secrets_only(card["summary"])[:3000 - len(suffix)] + suffix})
    if not cards:
        return {"code": "retry_no_failed_cards"}
    spec = {
        "title": ("返工 · " + redact_secrets_only(approved["title"]))[:160],
        "goal": redact_secrets_only(approved.get("goal") or approved["scope"])[:MAX_DISPATCH_TEXT].rstrip(),
        "scope": redact_secrets_only(approved["scope"])[:MAX_DISPATCH_TEXT].rstrip(),
        "cards": cards,
        "rescueByLead": approved["rescueByLead"],
        "allowPartialAcceptance": approved["allowPartialAcceptance"],
    }
    return {"leadRole": approved.get("leadRole", "codex"), "spec": spec}


def pending(conn, session):
    return [json.loads(row[0]) for row in conn.execute(
        "SELECT card_json FROM shared_task_drafts WHERE state='pending' AND expires_at>? "
        "AND desktop_session=? ORDER BY expires_at", (time.time(), session))]


def _verified_card(raw, args_sha):
    try:
        card = json.loads(raw)
        frozen_digest = card["displayedDigest"]
        if (frozen_digest != digest({key: value for key, value in card.items() if key != "displayedDigest"})
                or args_sha != card["argsSha"] or args_sha != digest(card.get("requestArgs", card["draft"]))):
            raise ValueError("approval card drift")
    except (KeyError, TypeError, ValueError):
        raise _denied("task_draft_changed") from None
    return card


def approved_card(conn, task_id):
    from .pool_runtime import child_card, linked_run

    run = linked_run(conn, task_id)
    if run:
        return child_card(conn, task_id, run)
    if not _has_table(conn, "task_preauthorizations"):
        if _has_table(conn, "shared_task_drafts") and conn.execute(
                "SELECT 1 FROM shared_task_drafts WHERE task_id=? AND state='committed'", (task_id,)).fetchone():
            raise _denied("task_preauthorization_required")
        return None
    # Older installations can be inspected read-only before their first migration.
    pinned = "p.displayed_digest" if any(c[1] == "displayed_digest" for c in conn.execute(
        "PRAGMA table_info(task_preauthorizations)")) else "''"
    row = conn.execute(f"SELECT d.card_json,d.args_sha,d.state,p.revoked,{pinned} FROM task_preauthorizations p "
                       "LEFT JOIN shared_task_drafts d ON d.request_id=p.request_id AND d.task_id=p.task_id "
                       "WHERE p.task_id=?", (task_id,)).fetchone()
    if not row:
        if conn.execute("SELECT 1 FROM shared_task_drafts WHERE task_id=? AND state='committed'", (task_id,)).fetchone():
            raise _denied("task_preauthorization_required")
        return None
    if row[2] != "committed" or row[3] != 0:
        raise _denied("task_preauthorization_required")
    card = _verified_card(row[0], row[1])
    if (row[4] or "requestArgs" in card) and row[4] != card["displayedDigest"]:
        raise _denied("task_draft_changed")
    return card


def _approval_pins(service, deployment, card, sid, *, queued_pins=None):
    """Bind the approved plan to the exact deployment and participant identities."""
    if service._active_operation_grant is not None or service._shared_setup_active:
        raise _denied("task_queue_busy")
    role, generation = service._read_live_control_state()
    lead = card["draft"].get("leadRole", "codex")
    binding = service.binding(lead) or {}
    root = service.acceptor_trust_root() or {}
    root_expiry = parse_timestamp(str(root.get("valid_until") or ""))
    workspace = card.get("projectWorkspace")
    if not workspace and card["draft"].get("projectId", "proj-default") != "proj-default":
        raise _denied("project_repo_invalid")
    if workspace is not None and (
            card["draft"].get("projectWorkspace") != workspace or card["draft"].get("baseCommit") != card.get("baseCommit")
            or (card["draft"].get("projectId") or "proj-default") == "proj-default"):
        raise _denied("task_draft_changed")
    if (role != lead or generation != card["controlGeneration"]
            or sid != deployment["approval_client_sid"]
            or service._controller_binding_problem(lead)[0]
            or str(binding.get("generation")) != card["bindingGeneration"]
            or card["deploymentId"] != deployment["deployment_id"]
            or card["ledgerId"] != deployment["ledger_instance_id"]
            or (workspace is None and card.get("baseCommit", "") != (deployment.get("attempt_worktree") or {}).get("pilot_base", ""))
            or root.get("generation") != 1 or root.get("issuer_id") != "codex-independent"
            or root.get("revoked_at") or (root.get("valid_until") and
                (not root_expiry or root_expiry <= datetime.now(timezone.utc)))
            or root.get("deployment_id") != deployment["deployment_id"]
            or root.get("ledger_instance_id") != deployment["ledger_instance_id"]):
        raise _denied()

    draft = card["draft"]
    _require_zcode_card(service, card)
    plan_digest = service._task_plan_digest({"scope": _execution_scope(draft), "plan_json": canonical(draft["plan"])})
    identities = []
    seen_targets = set()
    for entry in draft["plan"]:
        key = entry["session"]
        target = service.binding(key) or {}
        if target.get("harness") and target["harness"] != entry["harness"]:
            raise _denied()
        if target.get("host") and target.get("session_id"):
            identity = canonical_identity(target["host"], target["session_id"])
            if identity in seen_targets:
                raise _denied()
            seen_targets.add(identity)
        identities.append((key, tuple(target.get(field) for field in (
            "host", "session_id", "workspace", "account", "transport", "harness", "generation", "revoked_at",
        ))))
    authority = tuple(root.get(field) for field in (
        "issuer_id", "generation", "token_sha256", "request_id", "public_session_sha256", "valid_until",
    ))
    pins = plan_digest, digest([authority, identities])
    if queued_pins is not None and pins != queued_pins:
        raise _denied("stale")

    if workspace is not None:
        from .project_repository import ProjectRepositoryError, inspect_deployment_repository

        if queued_pins is not None:
            service._worktree_policy({"base": card["baseCommit"]}, approved=card)
        else:
            try:
                identity = inspect_deployment_repository(deployment, workspace)
            except ProjectRepositoryError as exc:
                raise _denied(str(exc)) from None
            if identity != (workspace, card["baseCommit"]):
                raise _denied("worktree_base_mismatch")

    from .headless_coordinator import registered_cli_identity, runner_online

    workers = card_execution_roles(card)
    frozen = card.get("cliExecutionIdentities", {})
    required = getattr(service, "_headless_require_cli_identity", False)
    identity_unavailable = False
    for role, mode in frozen_execution_modes(card).items():
        if mode == "cli" and role in workers and (required or role in frozen):
            observed = registered_cli_identity(service, role)
            if queued_pins is not None and not runner_online(service, role):
                observed = None
            if role not in frozen or (observed is not None and observed != frozen[role]):
                raise _denied("stale")
            identity_unavailable |= observed is None
    _check_execution_modes(service, draft, workers, card["approvalPolicy"])
    if identity_unavailable:
        raise _denied("headless_cli_identity_unverified")
    return pins


def _record_draft_history(conn, request_id, card, desktop_session, outcome, *, task_id=None):
    from .approval_history import record_history_in_tx

    draft = card.get("draft") if isinstance(card, dict) else {}
    if not isinstance(draft, dict):
        draft = {}
    lead = str(draft.get("leadRole") or "codex")
    roles = [{"name": lead, "is_lead": True}]
    for step in (draft.get("plan") or []):
        p = str(step.get("participant") or "") if isinstance(step, dict) else ""
        if p and p != lead:
            roles.append({"name": p, "is_lead": False})
    meta = {
        "request_id": request_id,
        "blueprint_id": str(draft.get("blueprintId") or ""),
        "digest": str(card.get("displayedDigest") or "")[:24],
    }
    if task_id:
        meta["task_id"] = str(task_id)
    now = time.time()
    record_history_in_tx(
        conn,
        kind="task",
        request_id=request_id,
        title=str(draft.get("title") or f"任务 {request_id}"),
        summary=str(draft.get("scope") or ""),
        outcome=outcome,
        project_id=str(draft.get("projectId") or "proj-default"),
        desktop_session=int(desktop_session or 0),
        roles=roles,
        meta=meta,
        created_at=now,
        decided_at=now,
    )


def decide(service, deployment, request, caller):
    request_id = request["request_id"]
    decision = request["decision"]
    if not DRAFT_ID.fullmatch(request_id) or decision not in ("status", "reject", "approve"):
        raise _denied()
    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_tables(conn)
        row = conn.execute("SELECT card_json,desktop_session,expires_at,state,task_id,args_sha "
                           "FROM shared_task_drafts WHERE request_id=?", (request_id,)).fetchone()
        if not row or row[1] != caller.session_id or service._current_desktop_session() != caller.session_id:
            raise _denied()
        card = _verified_card(row[0], row[5])
        if not hmac.compare_digest(card["displayedDigest"], request["displayed_digest"]):
            raise _denied("task_draft_changed")
        reply = _reply(conn, request_id, row[2:5])
        if decision == "status" or reply["state"] != "pending":
            return reply
        if decision == "reject":
            if conn.execute("UPDATE shared_task_drafts SET state='rejected' WHERE request_id=? "
                            "AND state='pending' AND expires_at>?", (request_id, time.time())).rowcount != 1:
                raise _denied()
            _record_draft_history(conn, request_id, card, caller.session_id, "rejected")
            conn.execute("COMMIT")
            return {"ok": True, "requestId": request_id, "state": "rejected"}
        _require_blueprint_revision(conn, card["draft"], caller.session_id, request_id)
        _require_controller_generation(conn, card)
        validate_start_scope(conn, deployment, card, request_id, include_pending=False)
        if conn.execute("SELECT 1 FROM tasks WHERE status='paused' LIMIT 1").fetchone():
            raise _denied("task_paused")
        if service._unconfirmed_write_locks(conn_override=conn, ignore_healthy_active_worktrees=True):
            raise _denied("unconfirmed_write_lock")
        if card["draft"].get("readonlyMounts"):
            from .readonly_mounts import MountError, approval_mirrors_ready

            try:
                ready = approval_mirrors_ready(service, deployment, card)
            except MountError as exc:
                raise _denied(str(exc)) from None
            if not ready:
                return {"ok": True, "requestId": request_id, "state": "readonly_mount_preparing"}
        plan_digest, _ = _approval_pins(service, deployment, card, caller.user_sid)
        if card.get("projectWorkspace"):
            service._worktree_policy({"base": card["baseCommit"]}, approved=card, import_approved=True)
        conn.execute("COMMIT")
    return _commit_start(service, deployment, request_id, card, row[0], caller.user_sid,
                         caller.session_id, plan_digest)


def _commit_start(service, deployment, request_id, card, raw_card, sid, session, plan_digest, *,
                  queued_environment=None):
    from .admin_auth import sign_operation_grant

    queued = queued_environment is not None
    issuer = deployment["trusted_issuers"]["shared-setup"]
    lead = card["draft"].get("leadRole", "codex")
    grant = sign_operation_grant(secret=issuer["key_material"], issuer_id="shared-setup", role=lead,
                                 action="create_task", ledger_id=card["ledgerId"], deployment_id=card["deploymentId"],
                                 control_generation=card["controlGeneration"], binding_generation=card["bindingGeneration"])

    def commit_start(conn, task_id):
        _require_blueprint_revision(conn, card["draft"], session, request_id)
        _require_controller_generation(conn, card)
        # Store.record already applied task and branch rows in this transaction.
        task = conn.execute("SELECT source FROM tasks WHERE task_id=? "
                            f"AND status NOT IN {TERMINAL_TASK_STATES}", (task_id,)).fetchone()
        validate_start_scope(conn, deployment, card, request_id, created_task_id=task_id,
                             include_pending=False, legacy_queue=queued)
        if conn.execute("SELECT 1 FROM tasks WHERE status='paused' LIMIT 1").fetchone():
            raise _denied("task_paused")
        if service._unconfirmed_write_locks(conn_override=conn, ignore_healthy_active_worktrees=not queued):
            raise _denied("task_queue_busy" if queued else "unconfirmed_write_lock")
        if not task or task[0] != "real" or service._current_desktop_session() != session:
            raise _denied()
        head = conn.execute("SELECT request_id,approved_by_sid,displayed_digest,plan_digest,environment_digest "
                            "FROM shared_task_queue ORDER BY seq LIMIT 1").fetchone()
        expected = (request_id, sid, card["displayedDigest"], plan_digest, queued_environment) if queued else None
        if queued and (tuple(head) if head else None) != expected:
            raise _denied("task_queue_changed")
        plan = conn.execute("SELECT plan_version,plan_digest FROM plan_confirmations WHERE task_id=? "
                            "AND confirmed=0", (task_id,)).fetchone()
        if not plan or tuple(plan) != (1, plan_digest):
            raise _denied()
        if conn.execute("UPDATE shared_task_drafts SET state='committed',task_id=? "
                        "WHERE request_id=? AND state=? AND (? OR expires_at>?) AND task_id IS NULL "
                        "AND card_json=? AND args_sha=?",
                        (task_id, request_id, "queued" if queued else "pending", queued,
                         time.time(), raw_card, card["argsSha"])).rowcount != 1:
            raise _denied()
        if queued:
            conn.execute("DELETE FROM shared_task_queue WHERE request_id=?", (request_id,))
        conn.execute("UPDATE plan_confirmations SET confirmed=1,confirmed_by=?,confirmed_at=? "
                     "WHERE task_id=?", (lead, utcnow(), task_id))
        conn.execute("INSERT INTO task_preauthorizations (task_id,request_id,deployment_id,ledger_id,plan_version,"
                     "plan_digest,control_generation,approved_by_sid,roles_json,tools_json,max_attempts_per_role,"
                     "revoked,displayed_digest) VALUES (?,?,?,?,?,?,?,?,?,?,1,0,?)",
                     (task_id, request_id, card["deploymentId"], card["ledgerId"], plan[0], plan[1],
                      card["controlGeneration"], sid,
                      canonical(card_execution_roles(card)),
                      canonical(TOOLS), card["displayedDigest"]))
        if "cards" in card["draft"]:
            from .dispatch_pool import initialize

            initialize(conn, task_id, card["draft"])
        _record_draft_history(conn, request_id, card, session, "used", task_id=task_id)

    service._shared_setup_active = True
    service.set_operation_grant(grant)
    try:
        result = service.create_task(
            title=card["draft"]["title"],
            scope=_execution_scope(card["draft"]),
            plan=card["draft"]["plan"],
            actor=lead,
            require_plan_confirm=True,
            allow_multiple=not queued,
            _shared_start_commit=commit_start,
            _dispatch_pool="cards" in card["draft"],
        )
    finally:
        service.set_operation_grant(None)
        service._shared_setup_active = False
    return {"ok": True, "requestId": request_id, "state": "committed", "taskId": result["task"]["task_id"]}


def _promote(service, deployment, session):
    """Retire invalid heads and start at most one still-authorized FIFO entry."""
    while True:
        with service.store.connect() as conn:
            if not _has_table(conn, "shared_task_queue"):
                return
            row = conn.execute(
                "SELECT q.request_id,q.approved_by_sid,q.displayed_digest,q.plan_digest,q.environment_digest,"
                "d.card_json,d.args_sha,d.state,d.task_id,d.desktop_session FROM shared_task_queue q "
                "LEFT JOIN shared_task_drafts d ON d.request_id=q.request_id ORDER BY q.seq LIMIT 1").fetchone()
            if row is None:
                if conn.execute("SELECT 1 FROM shared_task_drafts WHERE state='queued' LIMIT 1").fetchone():
                    raise _denied("task_queue_invalid")
                return
            if row[7] != "queued" or row[8] is not None:
                raise _denied("task_queue_invalid")
            if not _can_start(service, conn):
                return "task_queue_busy"
        request_id, sid, displayed_digest, plan_digest, environment_digest, raw_card, args_sha = row[:7]
        card = None
        try:
            verified = _verified_card(raw_card, args_sha)
            if verified.get("requestId") != request_id or verified["displayedDigest"] != displayed_digest:
                raise _denied("task_draft_changed")
            card = verified
            with service.store.connect() as conn:
                _require_blueprint_revision(conn, card["draft"], session, request_id)
            if row[9] == session:
                _approval_pins(service, deployment, card, sid, queued_pins=(plan_digest, environment_digest))
                _commit_start(service, deployment, request_id, card, raw_card, sid, session, plan_digest,
                              queued_environment=environment_digest)
                return
        except DomainError as exc:
            if exc.code in (
                    "task_queue_busy", "task_queue_changed", "headless_cli_identity_unverified",
                    "cli_execution_unavailable", "desktop_execution_unavailable", "project_repo_unreadable",
                    "project_staging_acl_unverified", "project_staging_unavailable", "project_base_pin_unreadable",
                    "project_base_unavailable", "project_base_pin_failed", "worktree_path_invalid",
            ):
                return exc.code
            if exc.code not in (
                    "task_start_scope_denied", "blueprint_revision_conflict", "stale", "task_draft_changed",
                    "worktree_base_mismatch", "project_repo_invalid", "project_base_pin_missing",
            ) and not (card and card.get("projectWorkspace") and exc.code == "worktree_path_overlap"):
                # Deployment-wide or unknown failure: preserve the approved queue.
                raise
        with service.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            head = conn.execute("SELECT request_id FROM shared_task_queue ORDER BY seq LIMIT 1").fetchone()
            if not head or head[0] != request_id:
                return "task_queue_changed"
            if conn.execute("UPDATE shared_task_drafts SET state='stale' WHERE request_id=? "
                            "AND state='queued' AND task_id IS NULL AND card_json=? AND args_sha=?",
                            (request_id, raw_card, args_sha)).rowcount != 1:
                return "task_queue_changed"
            conn.execute("DELETE FROM shared_task_queue WHERE request_id=?", (request_id,))
            if card is not None:
                _record_draft_history(conn, request_id, card, int(row[9]), "stale")
            elif _has_table(conn, "approval_decision_history"):
                # Keep the previous trusted history content when raw card bytes drift.
                now = time.time()
                conn.execute("UPDATE approval_decision_history SET outcome='stale',decided_at=?,sort_ts=max(sort_ts,?) "
                             "WHERE kind='task' AND request_id=? AND outcome='queued'", (now, now, request_id))
            conn.execute("COMMIT")


def _require_controller_generation(conn, card):
    lead = card["draft"].get("leadRole", "codex")
    controller = conn.execute("SELECT control_role,generation FROM control_state WHERE id=1").fetchone()
    binding = conn.execute("SELECT generation,revoked_at FROM bindings WHERE role=?", (lead,)).fetchone()
    if (not controller or tuple(controller) != (lead, card["controlGeneration"])
            or not binding or binding[1] or str(binding[0]) != card["bindingGeneration"]):
        raise _denied("stale")


def _require_zcode_card(service, card):
    if any(row["participant"] == "zcode" for row in card["draft"]["plan"]):
        if (not service._zcode_registered() or card.get("approvalPolicy") == "strict"
                or card.get("zcodePinDigest") != digest(service._headless_zcode_pin)):
            raise _denied()


def _require_approved_plan(conn, service, deployment, task_id):
    from .pool_runtime import child_card, linked_run

    run = linked_run(conn, task_id)
    if run:
        if run[5] is not None:
            raise _denied("task_preauthorization_required")
        parent_roles, policy = _require_approved_plan(conn, service, deployment, run[0])
        child_card(conn, task_id, run)
        leaf = conn.execute(
            "SELECT t.status,t.scope,t.plan_json,p.plan_digest,p.confirmed,t.cancel_state FROM tasks t "
            "JOIN plan_confirmations p ON p.task_id=t.task_id WHERE t.task_id=?", (task_id,),
        ).fetchone()
        if (run[2] not in parent_roles or not leaf
                or leaf[0] in (*TERMINAL_TASK_STATES, "paused", "cancel_requested")
                or (leaf[5] or "none") not in ("", "none")
                or leaf[4] != 1 or service._task_plan_digest({"scope": leaf[1], "plan_json": leaf[2]}) != leaf[3]):
            raise _denied("task_preauthorization_required")
        return (run[2],), policy
    task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    approved = conn.execute(
        "SELECT p.plan_digest,p.control_generation,c.plan_digest,d.state,p.roles_json FROM task_preauthorizations p "
        "JOIN plan_confirmations c ON c.task_id=p.task_id AND c.plan_version=p.plan_version "
        "JOIN shared_task_drafts d ON d.request_id=p.request_id AND d.task_id=p.task_id "
        "WHERE p.task_id=? AND p.deployment_id=? AND p.ledger_id=? AND p.approved_by_sid=? "
        "AND p.revoked=0 AND p.tools_json=? AND p.max_attempts_per_role=1 AND c.confirmed=1",
        (task_id, deployment["deployment_id"], deployment["ledger_instance_id"], deployment["approval_client_sid"],
         canonical(TOOLS)),
    ).fetchone()
    root = conn.execute("SELECT generation,issuer_id,revoked_at,valid_until FROM acceptor_trust_root "
                        "WHERE id=1 AND deployment_id=? AND ledger_instance_id=?",
                        (deployment["deployment_id"], deployment["ledger_instance_id"])).fetchone()
    root_expiry = parse_timestamp(root[3]) if root and root[3] else None
    if (not task or task["source"] != "real" or task["cancel_state"] not in ("", "none")
            or task["status"] in (*TERMINAL_TASK_STATES, "paused")
            or not approved or approved[0] != approved[2] or approved[0] != service._task_plan_digest(dict(task))
            or approved[3] != "committed"
            or not root or tuple(root[:3]) != (1, "codex-independent", "")
            or (root[3] and (not root_expiry or root_expiry <= datetime.now(timezone.utc)))):
        raise _denied("task_preauthorization_required")
    codex_headless = "codex" in getattr(service, "_headless_runner_roles", ())
    plan = service.normalize_plan(json.loads(task["plan_json"]))
    card = approved_card(conn, task_id)
    _require_controller_generation(conn, card)
    _require_zcode_card(service, card)
    if approved[1] != card["controlGeneration"]:
        raise _denied("task_preauthorization_required")
    lead = card["draft"].get("leadRole", "codex")
    service._require_six_host_plan(plan, allow_subset=True, allow_codex_solo=codex_headless, lead_role=lead,
                                   allow_zcode=service._zcode_registered(), allow_pool_solo="cards" in card["draft"])
    codex_worker = card.get("codexWorker") is True
    if codex_worker and not codex_headless:
        raise _denied("task_preauthorization_required")
    roles = card_execution_roles(card)
    policy = card.get("approvalPolicy", "default")
    if approved[4] != canonical(roles) or policy not in APPROVAL_POLICIES:
        raise _denied("task_preauthorization_required")
    return roles, policy


def require_policy(conn, service, task_id, role, tool, attempt):
    """Verify authorization against the live approved plan in the caller's transaction."""
    deployment, _ = service._load_deployment()
    if (not deployment or not enabled(service, deployment)
            or tool not in TOOLS or type(attempt) is not int or attempt != 1):
        raise _denied("task_preauthorization_required")
    roles, policy = _require_approved_plan(conn, service, deployment, task_id)
    if role not in roles or "cards" in ((approved_card(conn, task_id) or {}).get("draft") or {}):
        raise _denied("task_preauthorization_required")
    branch = conn.execute("SELECT current_attempt,session_key,harness FROM branches WHERE task_id=? AND role=?",
                          (task_id, role)).fetchone()
    if not branch or tuple(branch) != ("1", role, role):
        raise _denied("task_preauthorization_required")
    return policy


def require_use(conn, service, task_id, role, tool, attempt, request_id, approval_mode, *, closed_pool=False):
    if closed_pool:
        from .dispatch_pool import PASS_STATES
        from .pool_runtime import child_card, linked_run

        run = linked_run(conn, task_id)
        if (not run or run[5] not in PASS_STATES or role != run[2] or attempt != 1 or tool not in TOOLS):
            raise _denied("task_preauthorization_required")
        deployment, _ = service._load_deployment()
        roles, _ = _require_approved_plan(conn, service, deployment, run[0])
        if role not in roles:
            raise _denied("task_preauthorization_required")
        child_card(conn, task_id, run)
    else:
        require_policy(conn, service, task_id, role, tool, attempt)
    row = conn.execute("SELECT request_id,approval_mode FROM task_policy_uses WHERE task_id=? AND role=? AND tool=?",
                       (task_id, role, tool)).fetchone()
    if not row or tuple(row) != (request_id, approval_mode):
        raise _denied("task_preauthorization_required")


def has_policy(conn, task_id):
    from .pool_runtime import linked_run

    if linked_run(conn, task_id):
        return True
    return (conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_preauthorizations'").fetchone()
            and conn.execute("SELECT 1 FROM task_preauthorizations WHERE task_id=?", (task_id,)).fetchone()) is not None


def _can_read_back_native_dispatch(conn, task_id, role):
    current = conn.execute(
        "SELECT b.status,a.state,a.delivery_id,a.worktree_json FROM branches b JOIN attempts a "
        "ON a.task_id=b.task_id AND a.role=b.role AND a.attempt_no=b.current_attempt "
        "WHERE b.task_id=? AND b.role=? AND b.harness=? AND b.session_key=? "
        "AND CAST(b.current_attempt AS INTEGER)>0",
        (task_id, role, role, role),
    ).fetchone()
    if current is None:
        return False
    branch_state, attempt_state, delivery_id, raw_worktree = current
    if not isinstance(delivery_id, str) or not delivery_id.strip():
        return False
    try:
        worktree = json.loads(raw_worktree or "{}")
    except (TypeError, ValueError):
        return False
    if (not isinstance(worktree, dict) or worktree.get("execution_origin") == "headless_cli"
            or worktree.get("dispatch_mode") == "manual_wake"):
        return False
    return ((branch_state == "running" and attempt_state == "delivered")
            or (branch_state in ("blocked", "delivering")
                and attempt_state in ("unknown", "delivering", "needs_verification")))


def advance(service, deployment):
    """Advance each approved parent separately, then check legacy FIFO reservations."""
    if not enabled(service, deployment):
        return
    from .final_write_closeout import reconcile
    from .headless_coordinator import expire

    with service.store.lock(), service.op_lock:
        live, _ = service._load_deployment()
        if live != deployment:
            return
        if getattr(service, "_headless_runner_roles", ()):
            expire(service, deployment)
        session = service._current_desktop_session()
        if session is None:
            return
        reconcile(service, deployment)
        with service.store.connect() as conn:
            current = conn.execute(
                "SELECT t.task_id,t.status,t.cancel_state,t.cancel_reason FROM tasks t "
                "JOIN task_preauthorizations p ON p.task_id=t.task_id "
                f"WHERE t.status NOT IN {TERMINAL_TASK_STATES} AND p.revoked=0 ORDER BY t.created_at,t.task_id"
            ).fetchall() if _has_table(conn, "task_preauthorizations") else []
        for task_id, status, cancel_state, cancel_reason in current:
            try:
                _advance_task(service, deployment, task_id, status, cancel_state, cancel_reason)
            except (DomainError, OSError, sqlite3.Error, ValueError):
                # Failed closeout or dispatch remains recoverable on that task.
                continue
        _promote(service, deployment, session)


def _advance_task(service, deployment, task_id, status, cancel_state, cancel_reason):
    from .headless_coordinator import runner_online
    from .task_stop_closeout import all_legacy_workers_blocked, close as close_stopped_task

    with service.store.connect() as conn:
        stopped_card = approved_card(conn, task_id)
    if stopped_card is None:
        return
    waiting_for_stop = False
    cancelled = cancel_state == "requested"
    blocked = ("cards" not in stopped_card["draft"]
               and all_legacy_workers_blocked(service, task_id, stopped_card))
    if cancelled or blocked:
        try:
            close_stopped_task(service, deployment, task_id, stopped_card,
                               reason=cancel_reason or ("人工终止" if cancelled else "all_workers_blocked"),
                               cancelled=cancelled)
        except (DomainError, OSError):
            if cancelled:
                return
            # A native dispatch may still need the original delivery receipt.
            waiting_for_stop = True
        else:
            return
    if status == "paused":
        return

    def blocked_step(conn, task_id):
        return conn.execute(
            "SELECT step_id,action,state FROM shared_pilot_steps "
            "WHERE task_id=? AND state<>'committed' AND action IN ('dispatch','review','codex_handback') "
            "ORDER BY rowid LIMIT 1",
            (task_id,),
        ).fetchone()

    def step(action, role, payload, suffix=""):
        request = {"op": "shared_pilot_step", "action": action, "task_id": task_id, "payload": payload,
                   "step_id": "-".join(("run", task_id, action, role)) + suffix}
        try:
            return service._execute_shared_pilot_step(request, deployment)
        except (DomainError, OSError):
            # An already reserved operation is held by its persisted step state.
            return {}

    recover_role = ""
    retry_epoch = ""
    with service.store.connect() as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        try:
            roles, policy = _require_approved_plan(conn, service, deployment, task_id)
            card = approved_card(conn, task_id)
            draft = card["draft"]
            execution_modes = frozen_execution_modes(card)
        except DomainError:
            return
        lead = draft.get("leadRole", "codex")
        participants = {entry["participant"] for entry in draft["plan"]}
        blocked = blocked_step(conn, task_id)
        if blocked:
            step_id, action, state = blocked
            if (action, state) != ("dispatch", "unknown"):
                return
            reserved = conn.execute(
                "SELECT role FROM shared_pilot_dispatch_roles WHERE task_id=? AND step_id=?",
                (task_id, step_id),
            ).fetchall()
            prefix = f"run-{task_id}-dispatch-"
            role = (reserved[0][0] if len(reserved) == 1 else
                    step_id[len(prefix):] if not reserved and step_id.startswith(prefix) else "")
            if (role not in ("dsh", "opencode") or role not in roles
                    or not _can_read_back_native_dispatch(conn, task_id, role)):
                # Keep the original reservation and write lock for independent review.
                return
            existing = conn.execute(
                "SELECT count(*) FROM shared_pilot_steps "
                "WHERE task_id=? AND action='verify_delivery' AND step_id LIKE ?",
                (task_id, f"run-{task_id}-verify_delivery-{role}-%"),
            ).fetchone()[0]
            if existing >= 12:
                return
            recover_role = role
            retry_epoch = f"r{existing + 1}"
    if waiting_for_stop and not recover_role:
        return
    if "cards" in draft:
        from .pool_runtime import advance as advance_pool

        advance_pool(service, deployment, task_id, card)
        return
    if recover_role:
        recovery = step("verify_delivery", recover_role, {"role": recover_role}, "-" + retry_epoch)
        if waiting_for_stop or not recovery.get("ok"):
            return
        with service.store.connect() as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            if blocked_step(conn, task_id):
                return
    branches = {branch["role"]: branch for branch in service.store.rows("branches", task_id=task_id)}
    if set(branches) != participants or any(service.branch_pause_reason(branch) for branch in branches.values()):
        return

    def note_wake_problem(role, code):
        if branches[role].get("blocker") != code:
            service._record("native.wake_waiting",
                            rows={"branches": service._branch_put(task_id, role, blocker=code)},
                            task_id=task_id, role=role, actor=lead, consume_proof=False)

    worker_roles = [r for r in roles if r != lead]
    for role in (lead, *worker_roles):
        branch = branches[role]
        payload = {"roles": [role]}
        if role in roles:
            binding = service.binding(role) or {}
            requested = execution_modes.get(role)
            use_cli = requested == "cli" if requested else (
                role in getattr(service, "_headless_runner_roles", ()) and policy != "strict"
            )
            if int(branch["current_attempt"] or 0) == 0 and requested and not execution_capabilities(
                service, role, policy,
            )[requested + "Ready"]:
                if role == "dsh" and requested == "desktop" and policy == "strict":
                    # Strict DSH may have last been verified by the CLI broker.
                    # Renew the native binding proof without starting an attempt.
                    epoch = digest([binding.get("generation"), binding.get("verified_at")])[:16]
                    step("verify_binding", role, {"role": role}, "-" + epoch)
                note_wake_problem(role, f"{role}_{requested}_execution_unavailable")
                continue
            if int(branch["current_attempt"] or 0) == 0 and not requested and role in getattr(service, "_headless_runner_roles", ()):
                if policy != "strict" and (
                    not _binding_fresh(binding)
                    or not runner_online(service, role)
                ):
                    note_wake_problem(role, f"{role}_headless_bridge_unavailable")
                    continue
                if policy == "strict" and json.loads(binding.get("evidence_json") or "{}").get("method") == "protected-desktop-cli-broker":
                    if role != "dsh":
                        continue
            if role == "dsh" and (
                not _binding_fresh(binding)
                or (policy == "strict" and json.loads(binding.get("evidence_json") or "{}").get("method") == "protected-desktop-cli-broker")
            ) and not (
                use_cli
            ):
                epoch = digest([binding.get("generation"), binding.get("verified_at")])[:16]
                if not step("verify_binding", role, {"role": role}, "-" + epoch).get("ok"):
                    note_wake_problem(role, "dsh_health_unverified")
                continue
            if not _binding_fresh(binding):
                if role == "opencode":
                    note_wake_problem(role, "opencode_health_unverified")
                continue
            base = card.get("baseCommit")
            if not base and draft.get("projectId", "proj-default") == "proj-default":
                base = (deployment.get("attempt_worktree") or {}).get("pilot_base")
            if not base or (draft.get("projectId", "proj-default") != "proj-default" and not card.get("projectWorkspace")):
                note_wake_problem(role, "worktree_base_unpinned")
                continue
            payload["isolated_retry"] = {"expected_attempt": 0, "base": base}
            if role in MANUAL_ROLES or use_cli:
                payload["isolated_retry"]["manual_wake"] = True
        if int(branch["current_attempt"] or 0) == 0:
            result = step("dispatch", role, payload)
            if role in ("dsh", "opencode") and not result.get("ok"):
                if result.get("state") == "unknown":
                    diagnostic = f"{role}_wake_unknown"
                elif result.get("code") == "worktree_session_busy":
                    diagnostic = f"{role}_idle_unverified"
                else:
                    diagnostic = f"{role}_wake_preflight_failed"
                note_wake_problem(role, diagnostic)
            if role in roles and use_cli and not result.get("ok"):
                note_wake_problem(role, f"{role}_headless_dispatch_unverified")
            if result.get("state") in ("unknown", "rejected") or (result.get("ok") and policy != "turbo"):
                return
            with service.store.connect() as conn:
                if blocked_step(conn, task_id):
                    return
    for role in (*worker_roles, lead):
        branch = branches[role]
        if branch["review_state"] == "accepted":
            continue
        if branch["current_attempt"] != "1":
            return
        receipt = service._latest_receipt(task_id, role, "handback", "accepted")
        attempt = service.attempt(task_id, role, 1)
        attempt_meta = json.loads(attempt.get("worktree_json") or "{}") if attempt else {}
        is_codex_headless = role == "codex" and attempt_meta.get("execution_origin") == "headless_cli"
        if role == lead and not is_codex_headless and not receipt:
            step("codex_handback", role, {"attempt_no": 1})
            return
        if not receipt or branch["handback_state"] != "final":
            return
        if role != lead or is_codex_headless:
            binding = service.binding(role)
            if not attempt or not binding:
                return
            try:
                with service.store.connect() as conn:
                    conn.execute("BEGIN")
                    service._verify_shared_handback(conn, task_id, role, binding, attempt, receipt)
            except DomainError:
                return
        step("review", role, {"role": role, "decision": "accept", "attempt_no": 1,
                              "handback_id": receipt["receipt_id"]})
        return


def _binding_fresh(binding):
    checked = parse_timestamp(str(binding.get("verified_at") or ""))
    return (binding.get("verified") == "1" and not binding.get("revoked_at") and checked is not None
            and datetime.now(timezone.utc) - checked <= timedelta(hours=24))
