"""Run each approved pool round through the existing isolated a1 workflow."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import json
import re
import sqlite3
import uuid

from . import dispatch_pool
from .core import TERMINAL_TASK_STATES, DomainError, EXIT_BLOCKED, canonical, digest, utcnow


def denied(code="pool_execution_unverified"):
    return DomainError(code, "批次工单运行证据未核实", exit_code=EXIT_BLOCKED)


def linked_run(conn, execution_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_pool_runs' AND type='table'").fetchone():
        return None
    return conn.execute(
        "SELECT task_id,card_id,role,run_key,rescue,outcome_state FROM dispatch_pool_runs WHERE execution_task_id=?",
        (execution_id,),
    ).fetchone()


def child_plan(definition, role, lead="codex"):
    from .core import Service

    plan = [{"participant": role, "task_role": definition["summary"], "write_scope": "scope:branch",
             "exclusive_paths": definition["paths"]}]
    observer = lead if role != lead else ("codex" if lead == "antigravity" else None)
    if observer:
        plan.insert(0, {"participant": observer, "task_role": "批次读回", "write_scope": "scope:readonly"})
    return Service.normalize_plan(plan)


def child_card(conn, execution_id, run):
    """Derive authority from the original High IL approval, never from child input."""
    from .shared_task_start import approved_card

    parent = approved_card(conn, run[0])
    if not parent or "cards" not in parent["draft"]:
        raise denied()
    draft = parent["draft"]
    definitions = dispatch_pool._ordered_cards(conn, run[0], draft)
    definition = next((row for row in definitions if row["cardId"] == run[1]), None)
    lead = draft.get("leadRole", "codex")
    if (not definition or (run[4] and (not draft["rescueByLead"] or run[2] != lead))
            or not run[4] and run[2] not in definition["eligibleRoles"]
            or not run[5] and (definition["runKey"] != run[3] or definition["assignedRole"] != run[2]
                              or definition["state"] != ("rescuing" if run[4] else "executing"))):
        raise denied()
    plan = child_plan(definition, run[2], lead)
    row = conn.execute("SELECT plan_json,source FROM tasks WHERE task_id=?", (execution_id,)).fetchone()
    if not row or row[0] != canonical(plan) or row[1] != "real":
        raise denied()
    isolated = {key: draft[key] for key in ("projectId", "baseCommit", "projectWorkspace", "blueprintDigest", "readonlyMounts") if key in draft}
    for field in ("modelOverrides", "effortOverrides"):
        isolated[field] = {key: value for key, value in draft.get(field, {}).items() if key == run[2]}
    isolated.update(leadRole=lead, plan=plan, executionModes={run[2]: "cli"})
    return {**parent, "draft": isolated, "codexWorker": run[2] == "codex"}


def active_parent_tasks(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_pool_approvals' AND type='table'").fetchone():
        return []
    return [row[0] for row in conn.execute(
        "SELECT t.task_id FROM tasks t JOIN dispatch_pool_approvals p ON p.task_id=t.task_id "
        f"WHERE t.source='real' AND t.status NOT IN {TERMINAL_TASK_STATES} "
        "AND t.status NOT IN ('paused','cancel_requested') AND t.cancel_state='none' "
        "ORDER BY t.created_at,t.task_id"
    )]


def active_role_runs(conn, role):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_pool_runs' AND type='table'").fetchone():
        return []
    return conn.execute(
        "SELECT r.task_id,r.run_key,r.execution_task_id FROM dispatch_pool_runs r JOIN dispatch_pool_cards c "
        "ON c.task_id=r.task_id AND c.run_key=r.run_key JOIN tasks t ON t.task_id=r.task_id WHERE r.role=? "
        f"AND t.status NOT IN {TERMINAL_TASK_STATES} "
        "AND c.state IN ('executing','rescuing') AND r.outcome_state IS NULL", (role,),
    ).fetchall()


def _materialize(service, task_id, parent, draft, definition, role, run):
    lead = draft.get("leadRole", "codex")
    plan = child_plan(definition, role, lead)
    now = utcnow()
    task = {"task_id": task_id, "title": definition["title"], "scope": draft["scope"],
            "plan_json": canonical(plan), "source": "real", "status": "open", "acceptance_state": "pending",
            "cancel_state": "none", "created_at": now, "updated_at": now}
    branches = [{"task_id": task_id, "role": row["participant"], "branch_id": task_id + "/" + row["participant"],
                 "title": row["participant"], "harness": row["harness"], "session_key": row["session"],
                 "task_role": row["task_role"], "write_scope": row["write_scope"], "current_attempt": "0",
                 "status": "pending", "review_state": "pending", "updated_at": now, "handback_state": ""}
                for row in plan]

    def confirm(conn):
        from .shared_task_start import approved_card, _require_controller_generation

        current = approved_card(conn, parent)
        if not current or current["draft"] != draft or tuple(linked_run(conn, task_id) or ())[:4] != (
                parent, definition["cardId"], role, run):
            raise denied()
        _require_controller_generation(conn, current)
        conn.execute("INSERT INTO plan_confirmations "
                     "(task_id,confirmed,confirmed_by,confirmed_at,plan_version,plan_digest) VALUES (?,1,?,?,1,?)",
                     (task_id, lead, now, service._task_plan_digest(task)))

    service._record("pool.execution_created", rows={"tasks": task, "branches": branches},
                    task_id=task_id, role=role, actor=lead, extra_tx=confirm, consume_proof=False)


def prepare_take(service, deployment, role, request, cli_identity):
    """Reserve before any launch. An already issued lease is never reassigned."""
    from .headless_coordinator import dsh_sandbox_degraded, registered_cli_identity, runner_online
    from .shared_task_start import _require_approved_plan, approved_card

    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if role == "dsh" and dsh_sandbox_degraded(service, cli_identity):
            return request
        if role in dispatch_pool.occupied_attempt_roles(conn):
            return request
        parents = active_parent_tasks(conn)
        reserved = active_role_runs(conn, role)
        if len(reserved) > 1:
            raise denied()
        if reserved:
            reserved_parent, reserved_run, execution = reserved[0]
            parents = [reserved_parent] if reserved_parent in parents else []
            if execution:
                attempt = conn.execute(
                    "SELECT state,native_delivery_json FROM attempts WHERE task_id=? AND role=? AND attempt_no='1'",
                    (execution, role),
                ).fetchone()
                if attempt and (attempt[0] not in ("worktree_reserved", "manual_awaiting_claim")
                                or attempt[1] not in (None, "", "{}")):
                    return request
        else:
            execution = None
        for parent in parents:
            try:
                roles, policy = _require_approved_plan(conn, service, deployment, parent)
                card = approved_card(conn, parent)
            except DomainError:
                continue
            if role not in roles or policy == "strict" or card.get("cliExecutionIdentities", {}).get(role) != cli_identity:
                continue
            draft = card["draft"]
            run = (reserved_run if reserved else
                   digest(["teamup-pool-run-v1", deployment["ledger_instance_id"], parent, role, request]))
            pinned_identities = card.get("cliExecutionIdentities", {})
            online_roles = {candidate for candidate in roles if candidate in pinned_identities
                            and runner_online(service, candidate)
                            and registered_cli_identity(service, candidate) == pinned_identities[candidate]
                            and (candidate != "dsh" or not dsh_sandbox_degraded(service))}
            conn.execute("SAVEPOINT allocate_card")
            try:
                item = dispatch_pool.allocate(conn, parent, draft, role, run, online_roles=online_roles,
                                              global_role_slot=True)
            except ValueError:
                conn.execute("ROLLBACK TO allocate_card")
                item = None
            finally:
                conn.execute("RELEASE allocate_card")
            if item is not None:
                break
        else:
            return request
        if not execution:
            while True:
                execution = f"T-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
                if not conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (execution,)).fetchone():
                    break
            dispatch_pool.bind_execution(conn, parent, draft, role, run, execution)
        conn.commit()
    if not service.store.row("tasks", task_id=execution):
        _materialize(service, execution, parent, draft, item, role, run)
    leaf = service.store.row("attempts", task_id=execution, role=role, attempt_no="1")
    if not leaf or leaf["state"] == "worktree_reserved":
        spec = {"expected_attempt": 0, "base": draft["baseCommit"], "manual_wake": True}
        with _operation(service, deployment, execution, role, "dispatch", run):
            service.dispatch(task_id=execution, roles=[role], actor=draft.get("leadRole", "codex"), isolated_retry=spec)
    return run


@contextmanager
def _operation(service, deployment, execution, role, action, run):
    from .admin_auth import sign_operation_grant
    from .shared_task_start import _require_approved_plan, approved_card

    with service.store.connect() as conn:
        parent = linked_run(conn, execution)
        roles, _ = _require_approved_plan(conn, service, deployment, execution)
        if not parent or parent[3] != run or role not in roles:
            raise denied()
        approved = approved_card(conn, parent[0])
    actor, generation = service._read_live_control_state()
    if not approved or actor != approved["draft"].get("leadRole", "codex") or service._active_operation_grant is not None or service._shared_pilot_step_context is not None:
        raise denied()
    args_sha = digest([execution, role, action, run])
    issuer = deployment["trusted_issuers"]["shared-setup"]
    grant = sign_operation_grant(
        secret=issuer["key_material"], issuer_id="shared-setup", role=actor, action=action,
        ledger_id=deployment["ledger_instance_id"], deployment_id=deployment["deployment_id"],
        control_generation=generation, binding_generation=str(service.binding(actor)["generation"]),
        task_id=execution, args_sha256=args_sha,
    )
    service._shared_pilot_step_context = {"task_id": execution, "action": action, "role": role, "args_sha256": args_sha}
    service.set_operation_grant(grant)
    try:
        yield
    finally:
        service.set_operation_grant(None)
        service._shared_pilot_step_context = None


def _checkout_unchanged(service, attempt, root):
    from .attempt_worktree import _git, _headless_untracked_files, _verify_tree_paths, _worktree_metadata, worktree_overlay_tree
    from .headless_coordinator import _lease

    meta = service._worktree_validate(attempt, at_base=True)
    repo, base = Path(meta["staging_repo"]), meta["base"]
    warm = _lease(attempt).get("warmInputCommit")
    if warm:
        if not isinstance(warm, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", warm):
            raise ValueError("invalid warm input commit")
        parent = _git(repo, "rev-list", "--parents", "--max-count=1", warm).split()
        if parent != [warm.encode("ascii"), base.encode("ascii")]:
            raise ValueError("warm input ancestry changed")
        observed = worktree_overlay_tree(repo, root, meta["branch"], base)
        return observed == _git(repo, "rev-parse", warm + "^{tree}").decode("ascii").strip()
    _verify_tree_paths(root)
    metadata = _worktree_metadata(repo, root, meta["branch"], base, base)
    changed = _git(repo, "diff", "--no-renames", "--name-only", "-z", base, "--", ".",
                   worktree=root, metadata=metadata, output_limit=4096)
    return not changed and not _headless_untracked_files(repo, root, metadata)


def preload_warm_handoff(service, conn, attempt, pool_run, definition) -> tuple[int, dict | None, str] | None:
    """Materialize an earlier stopped run into the fresh, still read-only leaf."""
    from .attempt_worktree import _git, apply_warm_worktree

    if definition.get("handoffMode") == "cold":
        return None
    if "warm_commit" not in dispatch_pool._run_column_names(conn):
        return None
    previous = conn.execute(
        "SELECT r.warm_commit,r.attempt,r.run_key,a.* FROM dispatch_pool_runs r "
        "JOIN attempts a ON a.task_id=r.execution_task_id AND a.role=r.role AND a.attempt_no='1' "
        "WHERE r.task_id=? AND r.card_id=? AND r.run_key<>? AND r.reason='verify_hook_failed' "
        "AND r.warm_commit IS NOT NULL AND r.ended_at IS NOT NULL AND a.state='stopped' "
        "AND a.write_state='stopped' ORDER BY r.rescue DESC,r.attempt DESC LIMIT 1",
        (pool_run[0], pool_run[1], pool_run[3]),
    ).fetchone()
    if not previous:
        return None
    commit, number, run = previous[:3]
    meta = json.loads(attempt["worktree_json"])
    repo, base = Path(meta["staging_repo"]), meta["base"]
    try:
        old = dict(previous)
        lease = json.loads(old["native_delivery_json"])
        old_meta = json.loads(old["worktree_json"])
        if (lease.get("run") != run or old_meta.get("base") != base
                or Path(old_meta["staging_repo"]) != repo
                or _git(repo, "rev-parse", "--verify", f"refs/teamup/warm/{run}").decode("ascii").strip() != commit):
            return None
        old_root, old_acl, old_frozen = service._manual_worktree_acl(old)
        old_acl.verify(old_root, writable=False, expected_root=old_frozen, require_no_write_handles=True)
    except (DomainError, OSError, ValueError, KeyError):
        return None
    root, acl, frozen = service._manual_worktree_acl(attempt)
    # Recover a prior interrupted preload before granting any worker access.
    acl.seal(root, require_no_write_handles=True, expected_root=frozen)
    acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
    try:
        applied = apply_warm_worktree(repo, root, meta["branch"], base, definition["paths"], commit)
    except (OSError, ValueError):
        if not _checkout_unchanged(service, attempt, root):
            raise DomainError("headless_diff_unverified", "热接棒回退后的冷工作树未核实")
        applied = False
    finally:
        acl.seal(root, require_no_write_handles=True, expected_root=frozen)
        acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
    if not applied:
        return None
    with service.store.connect() as update:
        update.execute(
            "UPDATE dispatch_pool_runs SET warm_from_attempt=? WHERE task_id=? AND run_key=? "
            "AND outcome_state IS NULL AND execution_task_id=?",
            (number, pool_run[0], pool_run[3], attempt["task_id"]),
        )
        update.commit()
    from .verify_hooks import stored_verify_failure

    return number, stored_verify_failure(lease, "verify_hook_failed"), commit


def _settle_run(service, deployment, task_id, draft, execution, role, run):
    from .headless_coordinator import _lease, public_reason
    from .shared_task_start import _require_approved_plan
    from .headless_coordinator import _remember_dsh_sandbox_failure
    from .task_stop_closeout import failed_before_claim, managed_runner_finished, runner_interrupted_sealed

    lead = draft.get("leadRole", "codex")
    attempt = service.store.row("attempts", task_id=execution, role=role, attempt_no="1")
    if not attempt:
        return False
    lease = _lease(attempt)
    if lease.get("run") != run:
        return False
    if attempt["state"] not in ("needs_verification", "handed_back"):
        return False
    root, acl, frozen = service._manual_worktree_acl(attempt)
    # Never reopen the failed directory or trust the runner to seal it.
    acl.seal(root, require_no_write_handles=True, expected_root=frozen)
    acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
    result = {}
    warm_commit = None
    if attempt["state"] == "handed_back":
        receipt = service._latest_receipt(execution, role, "handback", "accepted")
        if not receipt:
            raise denied()
        branch = service.branch(execution, role)
        if branch["status"] == "handed_back":
            with _operation(service, deployment, execution, role, "review", run):
                service.review(task_id=execution, role=role, decision="accept", attempt_no=1,
                               handback_id=receipt["receipt_id"], actor=lead)
        result = {"commit": json.loads(attempt["worktree_json"])["commit"], "receipt_id": receipt["receipt_id"]}
    else:
        reason = (lease.get("diagnostic") or {}).get("reasonCode")
        blocker = service.branch(execution, role).get("blocker")
        if blocker == "readonly_mount_tampered" or not public_reason(reason):
            reason = blocker
        if not public_reason(reason):
            return False
        # Coordinator restart/expiry can leave a held directory with no
        # final runner receipt. Keep that slot held rather than starting a
        # fresh writer while the original caller might still be alive.
        if not (failed_before_claim(service, attempt, lease) or managed_runner_finished(lease)
                or runner_interrupted_sealed(lease)):
            return False
        observed = lease.get("result") or {}
        underlying = None
        if reason in ("verify_hook_failed", "verify_hook_timeout"):
            if observed.get("sandboxFailureObserved") is True:
                underlying = "headless_sandbox_failed"
            elif observed.get("toolPermissionDeniedObserved") is True:
                underlying = "headless_tool_permission_denied"
        result["reason"] = reason
        # Only the protected coordinator compares the sealed checkout to the approved base.
        if (underlying or reason in dispatch_pool._FAST_FAILURES
                or reason in dispatch_pool._INTERRUPTED_REASONS
                or dispatch_pool._CLI_EXIT.fullmatch(reason)):
            try:
                result["verified_no_changes"] = _checkout_unchanged(service, attempt, root)
            except (DomainError, OSError, ValueError):
                result["verified_no_changes"] = False
        if underlying and (
            result.get("verified_no_changes") is True
            or (role == "dsh" and underlying == "headless_sandbox_failed")
        ):
            reason = result["reason"] = underlying
            _remember_dsh_sandbox_failure(service, role, lease, observed, reason)
        from .verify_hooks import stored_verify_failure

        failure = stored_verify_failure(lease, reason)
        if reason == "verify_hook_failed" and failure and not failure["mutatedWorktree"]:
            from .attempt_worktree import snapshot_warm_worktree

            with service.store.connect() as conn:
                definitions = dispatch_pool._ordered_cards(conn, task_id, draft)
            definition = next((card for card in definitions if card["runKey"] == run), None)
            if definition and definition.get("handoffMode") != "cold":
                try:
                    meta = json.loads(attempt["worktree_json"])
                    warm_commit = snapshot_warm_worktree(Path(meta["staging_repo"]), root, meta["branch"],
                                                        draft["baseCommit"], definition["paths"], run)
                except (OSError, ValueError, KeyError):
                    pass
        lease = {**lease, "state": "failed", "diagnostic": {"reasonCode": reason,
                 **({"verifyFailure": failure} if failure else {})}}

    def completed(conn):
        _require_approved_plan(conn, service, deployment, task_id)
        acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
        dispatch_pool.record_outcome(conn, task_id, draft, role, run, verified_sealed=True, **result)
        if warm_commit:
            conn.execute("UPDATE dispatch_pool_runs SET warm_commit=? WHERE task_id=? AND run_key=?",
                         (warm_commit, task_id, run))

    service._record(
        "pool.execution_sealed",
        rows={"attempts": {**attempt, "write_state": "stopped", "native_delivery_json": canonical(lease),
                           **({"state": "stopped"} if "reason" in result else {}),
                           "updated_at": utcnow()},
              "tasks": service._task_put(execution, status="pool_closed")},
        task_id=task_id, role=role, actor=lead, consume_proof=False,
        before_final_commit=completed,
    )
    return True


def _close_unavailable_rescue(service, task_id, card):
    from time import time

    from .core import parse_timestamp
    from .headless_coordinator import RUNNER_HEARTBEAT_STALE_SECONDS, registered_cli_identity, runner_online

    draft = card["draft"]
    if not draft.get("rescueByLead"):
        return
    lead = draft.get("leadRole", "codex")
    pinned = card.get("cliExecutionIdentities", {}).get(lead)
    if pinned and runner_online(service, lead) and registered_cli_identity(service, lead) == pinned:
        return
    with service.store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cards = dispatch_pool._ordered_cards(conn, task_id, draft)
        if any(item["state"] in ("executing", "rescuing") for item in cards) or dispatch_pool._runnable_queued(cards):
            return
        ended = conn.execute(
            "SELECT max(ended_at) FROM dispatch_pool_runs WHERE task_id=?", (task_id,),
        ).fetchone()[0]
        ended_at = parse_timestamp(ended) if ended else None
        if not ended_at or time() - ended_at.timestamp() < RUNNER_HEARTBEAT_STALE_SECONDS:
            return
        attempted = dispatch_pool._rescue_attempted(conn, task_id)
        pending = [item["runKey"] for item in cards if dispatch_pool._rescue_eligible(item, attempted)]
        if pending:
            dispatch_pool._ensure_runs_schema(conn)
            conn.executemany(
                "UPDATE dispatch_pool_runs SET rescue_skip='lead_offline_or_unconfigured' "
                "WHERE task_id=? AND run_key=? AND outcome_state='failed_exhausted' AND rescue_skip IS NULL",
                [(task_id, run) for run in pending],
            )
            dispatch_pool._cascade_upstream_failures(conn, task_id, draft)
            conn.commit()


def advance(service, deployment, task_id, card):
    """Reconcile durable leaf outcomes, then generate a single parent summary."""
    draft = card["draft"]
    with service.store.connect() as conn:
        rows = conn.execute(
            "SELECT execution_task_id,role,run_key FROM dispatch_pool_runs "
            "WHERE task_id=? AND outcome_state IS NULL AND execution_task_id IS NOT NULL",
            (task_id,),
        ).fetchall()
    for execution, role, run in rows:
        try:
            if _settle_run(service, deployment, task_id, draft, execution, role, run):
                return
        except (DomainError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            # Leave the affected run held. Other approved cards keep their
            # own slots and may settle independently.
            continue
    _close_unavailable_rescue(service, task_id, card)
    with service.store.connect() as conn:
        conn.execute("BEGIN")
        state = dispatch_pool.projection(conn, task_id, draft)
        if not state["terminal"]:
            return
        if state["canCollect"]:
            dispatch_pool.final_material(conn, task_id, draft)
    if not state["canCollect"]:
        from .task_stop_closeout import close

        close(service, deployment, task_id, card,
              reason="pool_partial_disallowed" if state["passedCount"] else "all_cards_failed", cancelled=False)
        return
    lead = draft.get("leadRole", "codex")
    branch = service.branch(task_id, lead)
    if branch["status"] == "pending":
        action, payload = "dispatch", {"roles": [lead]}
    elif branch["status"] == "running":
        action, payload = "codex_handback", {"attempt_no": 1}
    elif branch["status"] == "handed_back":
        receipt = service._latest_receipt(task_id, lead, "handback", "accepted")
        if not receipt:
            raise denied()
        action = "review"
        payload = {"role": lead, "decision": "accept", "attempt_no": 1, "handback_id": receipt["receipt_id"]}
    else:
        return
    service._execute_shared_pilot_step(
        {"op": "shared_pilot_step", "action": action, "task_id": task_id,
         "payload": payload, "step_id": f"run-{task_id}-{action}-{lead}"}, deployment
    )


def task_ids(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_pool_runs' AND type='table'").fetchone():
        return frozenset()
    return frozenset(row[0] for row in conn.execute(
        "SELECT execution_task_id FROM dispatch_pool_runs WHERE execution_task_id IS NOT NULL"
    ))


def verify_final_worktrees(service, conn, task_id, approved, *, accepted_history=False):
    """Independently verify every released directory and every accepted handback."""
    from .headless_coordinator import require_completed

    material = dispatch_pool.final_material(conn, task_id, approved)
    passed = {item["executionTaskId"]: item for item in material["cards"] if item["state"] in dispatch_pool.PASS_STATES}
    columns = dispatch_pool._run_column_names(conn)
    infra = "infra_retry" if "infra_retry" in columns else "0"
    for execution, role, run, outcome, reason, classification in conn.execute(
            f"SELECT execution_task_id,role,run_key,outcome_state,reason,{infra} "
            "FROM dispatch_pool_runs WHERE task_id=?", (task_id,)):
        if not execution or not outcome:
            raise denied("pool_stop_evidence_required")
        a = conn.execute("SELECT * FROM attempts WHERE task_id=? AND role=? AND attempt_no='1'",
                         (execution, role)).fetchone()
        if not a or a["write_state"] not in ("stopped", "closed"):
            raise denied("pool_stop_evidence_required")
        attempt = dict(a)
        root, acl, frozen = service._manual_worktree_acl(attempt)
        acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
        item = passed.get(execution)
        if not item:
            dispatch_pool._require_stopped_failure(conn, execution, role, run, reason)
            if classification == 1:
                try:
                    unchanged = _checkout_unchanged(service, attempt, root)
                except (DomainError, OSError, ValueError):
                    unchanged = False
                if not unchanged:
                    raise denied("pool_infra_worktree_changed")
            continue
        receipt = conn.execute(
            "SELECT * FROM receipts WHERE receipt_id=? AND kind='handback' AND state='accepted' "
            "AND task_id=? AND role=? AND attempt_no='1' AND source='real'",
            (item["handbackId"], execution, role),
        ).fetchone()
        if not receipt:
            raise denied()
        hb = dict(receipt)
        if service._historical_digest_gaps(hb) or service._receipt_artifact_drift(role, hb):
            raise denied("artifact_drift")
        if accepted_history:
            require_completed(attempt)
            service._assert_pinned_worktree(attempt, hb)
        else:
            binding = conn.execute("SELECT * FROM bindings WHERE role=?", (role,)).fetchone()
            if not binding:
                raise denied()
            service._verify_shared_handback(conn, execution, role, dict(binding), attempt, hb, closed_pool=True)
    return material
