"""Coordinator ledger state for work cards approved as one batch."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import re

from .core import TERMINAL_TASK_STATES, digest, utcnow
from .dispatch_spec import CARD_ID, POOL_ROLES, normalize_dispatch_pool, normalize_exclusive_path, paths_overlap


PASS_STATES = frozenset(("passed", "rescued_passed"))
_ROLE_LAUNCH_FAILURES = frozenset((
    "headless_cli_pin", "headless_bad_model_override", "headless_bad_effort_override",
    "headless_worktree_identity", "headless_spawn_error", "headless_prompt_invalid",
))
_INTERRUPTED_REASONS = frozenset((
    "headless_runner_interrupted", "headless_coordinator_interrupted",
))
REWORK_CODES = _ROLE_LAUNCH_FAILURES | _INTERRUPTED_REASONS | frozenset((
    "verify_hook_failed", "verify_hook_timeout", "headless_write_scope_mismatch",
    "headless_no_project_changes", "headless_cli_failed", "headless_timed_out",
    "headless_output_limit", "headless_output_parse", "headless_tool_permission_denied",
    "headless_result_overdue", "headless_stalled", "headless_zero_progress_stalled", "readonly_mount_tampered",
    "headless_sandbox_failed", "headless_launch_failed",
    "pool_card_retry_requested",
))
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_RUN = re.compile(r"[a-f0-9]{64}")
_CLI_EXIT = re.compile(r"headless_cli_exit_[1-9][0-9]{0,9}")
_FAST_FAILURES = _ROLE_LAUNCH_FAILURES | frozenset(("headless_cli_failed", "headless_launch_failed",
                            "headless_tool_permission_denied", "headless_sandbox_failed"))
_DETERMINISTIC_COOLDOWN_REASONS = _ROLE_LAUNCH_FAILURES | frozenset(("headless_sandbox_failed",))
_RESCUE_SANDBOX_CIRCUIT_THRESHOLD = 2
_RETRY_COOLDOWN_SECONDS = (15, 60, 300)
_EXECUTION_TASK = re.compile(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}")
_ACTIVE = ("executing", "rescuing")
_RED = frozenset(("failed_exhausted", "rescue_failed", "blocked_non_retryable"))
_REASON_ZH = {
    "verify_hook_failed": "验证未通过", "verify_hook_timeout": "验证超时",
    "verify_hook_config_invalid": "验证配置无效", "headless_write_scope_mismatch": "改动超出独占写域",
    "headless_no_project_changes": "未产生有效改动", "headless_timed_out": "执行超时",
    "headless_launch_failed": "执行启动失败", "headless_bad_model_override": "模型或档位未通过校验",
    "headless_prompt_invalid": "执行参数或提示词校验失败",
    "headless_tool_permission_denied": "宿主拒绝执行工具命令",
    "headless_sandbox_failed": "宿主沙箱启动失败", "headless_stalled": "执行长时间无活动",
    "headless_zero_progress_stalled": "360s 零文件进展早退",
    "headless_result_overdue": "执行租约已过期", "headless_interrupted_hold": "执行中断，仍待核",
    "headless_runner_interrupted": "宿主或执行器中断，自动续跑",
    "headless_coordinator_interrupted": "协调器重启，自动续跑",
    "readonly_mount_tampered": "只读依赖挂载点已变更",
    "pool_card_retry_requested": "人工单卡止损切池",
    "upstream_dependency_failed": "上游依赖卡未通过",
}
_MAX_INTERRUPTED_RECOVERIES = 2
_MAX_MANUAL_RETRIES = 3


def _rescue_eligible(card, attempted):
    return (card["state"] == "failed_exhausted" and card["cardId"] not in attempted
            and not card.get("rescueSkip")
            and card["reasonCode"] not in ("verify_hook_config_invalid", "upstream_dependency_failed"))


def _rescue_attempted(conn, task_id):
    # Protected stop evidence is recorded before an interrupted rescue receives
    # a refund. Active runs and all substantive outcomes consume the slot.
    return {row[0] for row in conn.execute(
        "SELECT card_id FROM dispatch_pool_runs WHERE task_id=? AND rescue=1 "
        "AND NOT (coalesce(outcome_state,'')='queued' AND coalesce(reason,'') IN (?,?))",
        (task_id, "headless_runner_interrupted", "headless_coordinator_interrupted"),
    )}


def _require_transaction(conn):
    if not conn.in_transaction or conn.execute("PRAGMA query_only").fetchone()[0]:
        raise ValueError("pool_write_transaction_required")


def _definitions(approved):
    pool = normalize_dispatch_pool(approved)
    if not pool or any(approved.get(key) != value for key, value in pool.items()):
        raise ValueError("pool_approval_changed")
    return pool, digest(approved)


_RUNS_DDL = """CREATE TABLE {} (
            task_id TEXT NOT NULL, card_id TEXT NOT NULL, run_key TEXT NOT NULL UNIQUE, role TEXT NOT NULL,
            attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 11),
            infra_retry INTEGER NOT NULL DEFAULT 0 CHECK(infra_retry BETWEEN 0 AND 2),
            verified_no_changes INTEGER CHECK(verified_no_changes IN (0,1)),
            warm_commit TEXT, warm_from_attempt INTEGER, rescue_skip TEXT,
            rescue INTEGER NOT NULL CHECK(rescue IN (0,1)), reason TEXT, commit_sha TEXT, receipt_id TEXT UNIQUE,
            outcome_state TEXT CHECK(outcome_state IN ('queued','passed','failed_exhausted',
                                                        'rescued_passed','rescue_failed')),
            execution_task_id TEXT UNIQUE, started_at TEXT NOT NULL, ended_at TEXT,
            PRIMARY KEY(task_id,run_key), UNIQUE(task_id,card_id,rescue,attempt)
        )"""
_RUN_COLUMNS = ("task_id", "card_id", "run_key", "role", "attempt", "rescue", "reason", "commit_sha",
                "receipt_id", "outcome_state", "execution_task_id", "started_at", "ended_at")


def _run_column_names(conn):
    return {row[1] for row in conn.execute("PRAGMA table_info(dispatch_pool_runs)")}


def _ensure_runs_schema(conn, *, create=False):
    schema = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name='dispatch_pool_runs' AND type='table'"
    ).fetchone()
    if not schema:
        if not create:
            raise ValueError("pool_runs_schema_unverified")
        conn.execute(_RUNS_DDL.format("dispatch_pool_runs"))
    elif "verified_no_changes" not in schema[0] or "BETWEEN 1 AND 11" not in schema[0]:
        columns = _run_column_names(conn)
        optional = ("infra_retry", "verified_no_changes", "warm_commit", "warm_from_attempt", "rescue_skip")
        if not set(_RUN_COLUMNS) <= columns or columns - {*_RUN_COLUMNS, *optional}:
            raise ValueError("pool_runs_schema_unverified")
        copied = ",".join(column for column in (*_RUN_COLUMNS, *optional) if column in columns)
        conn.execute("SAVEPOINT migrate_pool_runs")
        try:
            conn.execute(_RUNS_DDL.format("dispatch_pool_runs_migrating"))
            conn.execute(f"INSERT INTO dispatch_pool_runs_migrating ({copied}) "
                         f"SELECT {copied} FROM dispatch_pool_runs ORDER BY rowid")
            conn.execute("DROP TABLE dispatch_pool_runs")
            conn.execute("ALTER TABLE dispatch_pool_runs_migrating RENAME TO dispatch_pool_runs")
        except Exception:
            conn.execute("ROLLBACK TO migrate_pool_runs")
            conn.execute("RELEASE migrate_pool_runs")
            raise
        conn.execute("RELEASE migrate_pool_runs")
    columns = _run_column_names(conn)
    if "warm_commit" not in columns:
        conn.execute("ALTER TABLE dispatch_pool_runs ADD COLUMN warm_commit TEXT")
    if "warm_from_attempt" not in columns:
        conn.execute("ALTER TABLE dispatch_pool_runs ADD COLUMN warm_from_attempt INTEGER")
    if "rescue_skip" not in columns:
        conn.execute("ALTER TABLE dispatch_pool_runs ADD COLUMN rescue_skip TEXT")


def initialize(conn, task_id, approved):
    """Insert the card rows in the transaction that commits the approved start."""
    _require_transaction(conn)
    pool, digest = _definitions(approved)
    conn.execute("CREATE TABLE IF NOT EXISTS dispatch_pool_approvals (task_id TEXT PRIMARY KEY, digest TEXT NOT NULL)")
    conn.execute("INSERT INTO dispatch_pool_approvals VALUES (?,?)", (task_id, digest))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS dispatch_pool_cards (
            task_id TEXT NOT NULL, card_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('queued','executing','passed','failed_exhausted',
                                               'rescuing','rescued_passed','rescue_failed')),
            role TEXT, attempt INTEGER NOT NULL CHECK(attempt BETWEEN 0 AND 3),
            run_key TEXT, reason TEXT,
            PRIMARY KEY(task_id,card_id), UNIQUE(task_id,ordinal), UNIQUE(task_id,run_key)
        )"""
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS dispatch_pool_one_active_role ON dispatch_pool_cards(task_id,role) "
        "WHERE state IN ('executing','rescuing')"
    )
    _ensure_runs_schema(conn, create=True)
    conn.executemany(
        "INSERT INTO dispatch_pool_cards VALUES (?,?,?,'queued',NULL,0,NULL,NULL)",
        ((task_id, card["cardId"], i) for i, card in enumerate(pool["cards"])),
    )


def _ensure_exclusions_schema(conn, *, create=False):
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='dispatch_pool_card_exclusions' AND type='table'"
    ).fetchone()
    if exists:
        return True
    if not create:
        return False
    conn.execute(
        """CREATE TABLE IF NOT EXISTS dispatch_pool_card_exclusions (
            task_id TEXT NOT NULL,
            card_id TEXT NOT NULL,
            role TEXT NOT NULL,
            excluded_at TEXT NOT NULL,
            PRIMARY KEY(task_id, card_id, role)
        )"""
    )
    return True


def excluded_roles_map(conn, task_id) -> dict[str, set[str]]:
    if not _ensure_exclusions_schema(conn, create=False):
        return {}
    out: dict[str, set[str]] = {}
    for card_id, role in conn.execute(
        "SELECT card_id,role FROM dispatch_pool_card_exclusions WHERE task_id=?", (task_id,)
    ):
        out.setdefault(card_id, set()).add(role)
    return out


def _runnable_queued(cards):
    """Queued cards whose upstream dependsOn cards have all passed."""
    state_by_id = {card["cardId"]: card["state"] for card in cards}
    return [
        card for card in cards
        if card["state"] == "queued"
        and not (card.get("dependsOn") and any(state_by_id.get(dep) not in PASS_STATES for dep in card["dependsOn"]))
    ]


def _cascade_upstream_failures(conn, task_id, approved):
    """Cascade-close queued downstream DAG dependents whose upstream reached a final unrescuable failure."""
    cards = _ordered_cards(conn, task_id, approved)
    lead = approved.get("leadRole", "codex")
    exclusions = excluded_roles_map(conn, task_id)
    attempted = _rescue_attempted(conn, task_id)
    circuit = _rescue_circuit_tripped(conn, task_id, lead)

    def _is_final_dead(card):
        if card["state"] in ("rescue_failed", "blocked_non_retryable"):
            return True
        if card["state"] != "failed_exhausted":
            return False
        if not approved.get("rescueByLead"):
            return True
        cid = card["cardId"]
        if card["reasonCode"] in ("verify_hook_config_invalid", "upstream_dependency_failed"):
            return True
        if lead in exclusions.get(cid, set()):
            return True
        if circuit or card.get("rescueSkip") == "lead_offline_or_unconfigured":
            return True
        return not _rescue_eligible(card, attempted)

    dead_ids = {c["cardId"] for c in cards if _is_final_dead(c)}
    if not dead_ids:
        return 0
    cascaded = 0
    changed = True
    while changed:
        changed = False
        for c in cards:
            if c["state"] == "queued" and any(dep in dead_ids for dep in (c.get("dependsOn") or ())):
                rowcount = conn.execute(
                    "UPDATE dispatch_pool_cards SET state='failed_exhausted', reason='upstream_dependency_failed' "
                    "WHERE task_id=? AND card_id=? AND state='queued'",
                    (task_id, c["cardId"]),
                ).rowcount
                if rowcount == 1:
                    c["state"] = "failed_exhausted"
                    c["reasonCode"] = "upstream_dependency_failed"
                    dead_ids.add(c["cardId"])
                    cascaded += 1
                    changed = True
    return cascaded


def exclude_role(conn, task_id, approved, card_id, role) -> list[str]:
    """Persist a per-card excluded role, ensuring role is eligible and at least one eligible role remains."""
    _require_transaction(conn)
    if not isinstance(role, str) or role not in POOL_ROLES:
        raise ValueError("pool_bad_exclude_role")
    cards = _ordered_cards(conn, task_id, approved)
    card = next((item for item in cards if item["cardId"] == card_id), None)
    if card is None:
        raise ValueError("pool_card_not_found")
    if role not in card["eligibleRoles"]:
        raise ValueError("pool_bad_exclude_role")
    _ensure_exclusions_schema(conn, create=True)
    current = excluded_roles_map(conn, task_id).get(card_id, set())
    updated = current | {role}
    if not (set(card["eligibleRoles"]) - updated):
        raise ValueError("pool_no_remaining_eligible_role")
    conn.execute(
        "INSERT OR IGNORE INTO dispatch_pool_card_exclusions (task_id,card_id,role,excluded_at) VALUES (?,?,?,?)",
        (task_id, card_id, role, utcnow()),
    )
    _cascade_upstream_failures(conn, task_id, approved)
    return sorted(updated)


def _ordered_cards(conn, task_id, approved):
    pool, digest = _definitions(approved)
    stamp = conn.execute("SELECT digest FROM dispatch_pool_approvals WHERE task_id=?", (task_id,)).fetchone()
    if not stamp or stamp[0] != digest:
        raise ValueError("pool_approval_changed")
    definitions = pool["cards"]
    skip = "r.rescue_skip" if "rescue_skip" in _run_column_names(conn) else "NULL"
    rows = conn.execute(
        f"SELECT c.card_id,c.ordinal,c.state,c.role,c.attempt,c.run_key,c.reason,{skip},r.rescue,r.outcome_state,r.reason "
        "FROM dispatch_pool_cards c LEFT JOIN dispatch_pool_runs r ON c.task_id=r.task_id AND c.run_key=r.run_key "
        "WHERE c.task_id=? ORDER BY c.ordinal", (task_id,),
    ).fetchall()
    if [(row[0], row[1]) for row in rows] != [(card["cardId"], i) for i, card in enumerate(definitions)]:
        raise ValueError("pool_approval_changed")
    cards = []
    for card, row in zip(definitions, rows, strict=True):
        card_id, _, state, role, attempt, run, reason, rescue_skip, rescue, outcome, run_reason = row
        if state == "failed_exhausted" and rescue == 1 and outcome == "queued" and run_reason in _INTERRUPTED_REASONS:
            # Older ledgers kept the pointer to the refunded rescue. The
            # corresponding terminal worker row still supplies stop evidence.
            prior = conn.execute(
                f"SELECT r.run_key,{skip} FROM dispatch_pool_runs r WHERE r.task_id=? AND r.card_id=? "
                "AND r.rescue=0 AND r.outcome_state='failed_exhausted' AND r.role=? AND r.reason=? "
                "ORDER BY r.attempt DESC LIMIT 1",
                (task_id, card_id, role, reason),
            ).fetchone()
            if prior:
                run, rescue_skip = prior
        cards.append({**card, "state": state, "assignedRole": role, "attempt": attempt,
                      "runKey": run, "reasonCode": reason, "rescueSkip": rescue_skip})
    return cards


def _quick_infra_failure(reason, started, ended, runtime_ms=None):
    if not reason or not (reason in _FAST_FAILURES or _CLI_EXIT.fullmatch(reason)):
        return False
    seconds = (datetime.fromisoformat(ended) - datetime.fromisoformat(started)).total_seconds()
    return 0 <= seconds < 60 and (runtime_ms is None or type(runtime_ms) is int and 0 <= runtime_ms < 60000)


def _retry_history(conn, task_id):
    """Use completed runs only, so restart and lease replay cannot reset cooldowns."""
    failed_roles, streaks, latest, stopped = {}, {}, {}, set()
    now = datetime.fromisoformat(utcnow())
    infra = "infra_retry" if "infra_retry" in _run_column_names(conn) else "0"
    scope = "task_id=?" if task_id is not None else "ended_at>=?"
    value = (task_id if task_id is not None else
             (now - timedelta(seconds=max(_RETRY_COOLDOWN_SECONDS))).isoformat(timespec="milliseconds"))
    rows = conn.execute(
        f"SELECT card_id,role,reason,outcome_state,started_at,ended_at,{infra} FROM dispatch_pool_runs "
        f"WHERE {scope} AND ended_at IS NOT NULL ORDER BY ended_at DESC, rowid DESC", (value,),
    )
    for card, role, reason, outcome, started, ended, classification in rows:
        if reason in _INTERRUPTED_REASONS:
            if role not in stopped:
                stopped.add(role)
            continue
        if reason:
            failed_roles.setdefault(card, set()).add(role)
        if role in stopped:
            continue
        ended_at = datetime.fromisoformat(ended)
        if outcome in PASS_STATES or not (
            classification
            or reason in _DETERMINISTIC_COOLDOWN_REASONS
            or _quick_infra_failure(reason, started, ended)
        ):
            stopped.add(role)
            continue
        latest.setdefault(role, ended_at)
        streaks[role] = streaks.get(role, 0) + 1
    cooling = {role for role, count in streaks.items()
               if (now - latest[role]).total_seconds() < _RETRY_COOLDOWN_SECONDS[min(count, 3) - 1]}
    health = {role: {"coolingUntil": int(latest[role].timestamp() * 1000) +
                                        _RETRY_COOLDOWN_SECONDS[min(streak, 3) - 1] * 1000,
                     "consecutiveFastFailures": streak, "tripped": role in cooling}
              for role, streak in streaks.items()}
    return failed_roles, cooling, health


def _rescue_circuit_tripped(conn, task_id, lead):
    """Trip lead rescue circuit after consecutive sandbox failures (worker or rescue) to prevent crash loops."""
    rows = conn.execute(
        "SELECT outcome_state,reason FROM dispatch_pool_runs "
        "WHERE task_id=? AND role=? AND ended_at IS NOT NULL "
        "ORDER BY ended_at DESC, rowid DESC LIMIT ?",
        (task_id, lead, _RESCUE_SANDBOX_CIRCUIT_THRESHOLD),
    ).fetchall()
    return (
        len(rows) >= _RESCUE_SANDBOX_CIRCUIT_THRESHOLD
        and all(outcome not in PASS_STATES and reason == "headless_sandbox_failed" for outcome, reason in rows)
    )


def occupied_attempt_roles(conn):
    """Keep a role held while its live attempt or an unconfirmed writer remains."""
    return {row[0] for row in conn.execute(
        "SELECT DISTINCT a.role FROM attempts a JOIN tasks t ON t.task_id=a.task_id "
        "WHERE t.source='real' AND ("
        f"(t.status NOT IN {TERMINAL_TASK_STATES} AND "
        "a.state IN ('claimed','needs_verification','unknown','timed_out')) OR "
        "(a.write_state IN ('writing','unknown') AND "
        "(coalesce(a.stop_state,'')<>'confirmed' OR coalesce(a.children_stop_state,'')<>'confirmed')))"
    )}


def allocate(conn, task_id, approved, role, run_key, *, online_roles=(), global_role_slot=False):
    """Assign a queued card to the authenticated idle role in one transaction."""
    _require_transaction(conn)
    if not isinstance(role, str) or role not in POOL_ROLES or not isinstance(run_key, str) or not _RUN.fullmatch(run_key):
        raise ValueError("pool_bad_allocation")
    _ensure_runs_schema(conn)
    cards = _ordered_cards(conn, task_id, approved)
    replay = conn.execute("SELECT role,reason,commit_sha FROM dispatch_pool_runs WHERE task_id=? AND run_key=?",
                          (task_id, run_key)).fetchone()
    if replay:
        if replay[0] != role:
            raise ValueError("pool_run_identity_changed")
        return next((card for card in cards if card["runKey"] == run_key and card["state"] in _ACTIVE
                     and replay[1] is None and replay[2] is None), None)
    active = [card for card in cards if card["state"] in _ACTIVE]
    if any(card["assignedRole"] == role for card in active):
        return None
    failed_roles, cooling, _ = _retry_history(conn, task_id)
    stuck_held = {row[0] for row in conn.execute(
        "SELECT r.role FROM dispatch_pool_runs r JOIN attempts a ON a.task_id=r.execution_task_id "
        "AND a.role=r.role AND a.attempt_no='1' "
        "WHERE r.task_id=? AND r.outcome_state IS NULL AND a.state='needs_verification'", (task_id,),
    )}
    if global_role_slot:
        held = occupied_attempt_roles(conn)
        if role in held or conn.execute(
            "SELECT 1 FROM dispatch_pool_cards c JOIN tasks t ON t.task_id=c.task_id "
            f"WHERE c.role=? AND c.state IN ('executing','rescuing') AND t.status NOT IN {TERMINAL_TASK_STATES}",
            (role,),
        ).fetchone():
            return None
        cooling |= _retry_history(conn, None)[1]
        actively_executing = {row[0] for row in conn.execute(
            "SELECT DISTINCT c.role FROM dispatch_pool_cards c JOIN tasks t ON t.task_id=c.task_id "
            f"WHERE c.role IS NOT NULL AND c.state IN ('executing','rescuing') "
            f"AND t.status NOT IN {TERMINAL_TASK_STATES} AND t.status<>'paused'"
        )}
        stuck_held |= (held - actively_executing)
    else:
        held = stuck_held
    if role in cooling:
        return None
    # Exclude broken/stuck (`needs_verification`/paused-held) roles from rotation eligibility, NOT healthy
    # sibling roles that are merely busy executing another active card — so a just-failed role yields its
    # card to an untried sibling instead of immediately recapturing the same card.
    online_healthy = set(online_roles) - cooling - stuck_held
    exclusions = excluded_roles_map(conn, task_id)
    runnable = _runnable_queued(cards)
    eligible = []
    for card in runnable:
        if role not in card["eligibleRoles"]:
            continue
        card_excluded = exclusions.get(card["cardId"], set())
        if role in card_excluded:
            continue
        failed = failed_roles.get(card["cardId"], set()) | card_excluded
        if role in failed and (set(card["eligibleRoles"]) & online_healthy) - failed:
            continue
        eligible.append(card)
    eligible.sort(key=lambda card: (card["runKey"] is None, card["eligibleRoles"][0] != role))
    rescue = False
    lead = approved.get("leadRole", "codex")
    if (not eligible and approved["rescueByLead"] and role == lead and not active
            and not runnable
            and not _rescue_circuit_tripped(conn, task_id, lead)):
        attempted = _rescue_attempted(conn, task_id)
        eligible = [card for card in cards
                    if _rescue_eligible(card, attempted) and lead not in exclusions.get(card["cardId"], set())]
        rescue = True
    if not eligible:
        return None
    card = eligible[0]
    if any(paths_overlap(path, other) for path in card["paths"]
           for current in active for other in current["paths"]):
        raise ValueError("pool_write_paths_overlap")
    attempt = card["attempt"] if rescue else card["attempt"] + 1
    if not rescue and attempt > card["maxAttempts"]:
        raise ValueError("pool_attempt_limit")
    number = conn.execute(
        "SELECT coalesce(max(attempt),0)+1 FROM dispatch_pool_runs WHERE task_id=? AND card_id=? AND rescue=?",
        (task_id, card["cardId"], int(rescue)),
    ).fetchone()[0]
    state = "rescuing" if rescue else "executing"
    changed = conn.execute(
        "UPDATE dispatch_pool_cards SET state=?,role=?,attempt=?,run_key=? "
        "WHERE task_id=? AND card_id=? AND state=?",
        (state, role, attempt, run_key, task_id, card["cardId"], card["state"]),
    ).rowcount
    if changed != 1:
        raise ValueError("pool_card_changed")
    conn.execute("INSERT INTO dispatch_pool_runs (task_id,card_id,run_key,role,attempt,rescue,started_at) "
                 "VALUES (?,?,?,?,?,?,?)", (task_id, card["cardId"], run_key, role, number, int(rescue), utcnow()))
    return {**card, "assignedRole": role, "state": state, "attempt": attempt, "runKey": run_key}


def bind_execution(conn, task_id, approved, role, run_key, execution_task_id):
    """Tie the reserved card to one immutable execution identity before granting writes."""
    _require_transaction(conn)
    if (not isinstance(execution_task_id, str) or not _EXECUTION_TASK.fullmatch(execution_task_id)
            or task_id == execution_task_id):
        raise ValueError("pool_bad_execution_identity")
    if not any(card["runKey"] == run_key and card["assignedRole"] == role and card["state"] in _ACTIVE
               for card in _ordered_cards(conn, task_id, approved)):
        raise ValueError("pool_stale_run")
    changed = conn.execute(
        "UPDATE dispatch_pool_runs SET execution_task_id=? WHERE task_id=? AND run_key=? AND role=? "
        "AND outcome_state IS NULL AND (execution_task_id IS NULL OR execution_task_id=?)",
        (execution_task_id, task_id, run_key, role, execution_task_id),
    ).rowcount
    if changed != 1:
        raise ValueError("pool_execution_identity_changed")


def _require_handback(conn, execution_id, approved, role, receipt_id, commit, run_key):
    try:
        row = conn.execute(
            "SELECT a.worktree_json,a.native_delivery_json,v.receipt_id,h.artifacts_json,h.content_sha256 FROM attempts a "
            "JOIN branches b ON b.task_id=a.task_id AND b.role=a.role AND b.current_attempt=a.attempt_no "
            "JOIN receipts h ON h.task_id=a.task_id AND h.role=a.role AND h.attempt_no=a.attempt_no "
            "JOIN receipts v ON v.task_id=a.task_id AND v.role=a.role AND v.attempt_no=a.attempt_no "
            "AND v.handback_id=h.receipt_id WHERE a.task_id=? AND a.role=? AND a.attempt_no='1' "
            "AND a.state='handed_back' AND a.write_state IN ('stopped','closed') "
            "AND b.status='reviewed' AND b.review_state='accepted' AND b.handback_state='final' "
            "AND h.receipt_id=? AND h.source='real' AND h.kind='handback' AND h.state='accepted' "
            "AND v.source='real' AND v.kind='review' AND v.state='accepted'",
            (execution_id, role, receipt_id),
        ).fetchall()
        (worktree_raw, delivery, review, artifacts, content_sha), = row
        worktree = json.loads(worktree_raw)
        delivery = json.loads(delivery)
        if (worktree["commit"] != commit or worktree["base"] != approved.get("baseCommit")
                or not _COMMIT.fullmatch(worktree["base"]) or worktree.get("execution_origin") != "headless_cli"
                or delivery.get("run") != run_key or delivery.get("state") != "finished"
                or not isinstance(review, str) or not review):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("pool_handback_evidence_changed") from None
    return review, worktree_raw, artifacts, content_sha


def _require_stopped_failure(conn, execution_id, role, run_key, reason):
    rows = conn.execute(
        "SELECT state,write_state,native_delivery_json FROM attempts "
        "WHERE task_id=? AND role=? AND attempt_no='1'", (execution_id, role),
    ).fetchall()
    try:
        (state, write_state, raw), = rows
        reported = json.loads(raw)
        if (state not in ("needs_verification", "stopped") or write_state not in ("stopped", "closed")
                or reported.get("run") != run_key or reported.get("state") not in ("failed", "finished")
                or reported.get("diagnostic", {}).get("reasonCode") != reason):
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ValueError("pool_stop_evidence_required") from None
    return reported


def record_outcome(conn, task_id, approved, role, run_key, *,
                   verified_sealed, verified_no_changes=False, reason=None, commit=None, receipt_id=None):
    """Commit a protected coordinator result after its no-open-writer check."""
    from .headless_coordinator import public_reason

    _require_transaction(conn)
    if verified_sealed is not True:
        raise ValueError("pool_stop_evidence_required")
    success = reason is None
    if success:
        if (not isinstance(commit, str) or not _COMMIT.fullmatch(commit)
                or not isinstance(receipt_id, str) or not re.fullmatch(r"R-[a-f0-9]{16}", receipt_id)):
            raise ValueError("pool_handback_required")
    elif not public_reason(reason) or commit is not None or receipt_id is not None:
        raise ValueError("pool_bad_outcome")
    _ensure_runs_schema(conn)
    cards = _ordered_cards(conn, task_id, approved)
    past = conn.execute(
        "SELECT card_id,role,rescue,reason,commit_sha,receipt_id,outcome_state,execution_task_id,started_at FROM dispatch_pool_runs "
        "WHERE task_id=? AND run_key=?", (task_id, run_key),
    ).fetchone()
    if not past or past[1] != role:
        raise ValueError("pool_stale_run")
    card = next(card for card in cards if card["cardId"] == past[0])
    rescue = bool(past[2])
    if past[6] is not None:
        if tuple(past[3:6]) != (reason, commit, receipt_id):
            raise ValueError("pool_outcome_changed")
        return past[6]
    if card["runKey"] != run_key or card["assignedRole"] != role or card["state"] != (
            "rescuing" if rescue else "executing"):
        raise ValueError("pool_stale_run")
    if not past[7]:
        raise ValueError("pool_execution_identity_required")
    ended = utcnow()
    infra = 0
    interrupted_refund = False
    manual_retry_refund = False
    if success:
        _require_handback(conn, past[7], approved, role, receipt_id, commit, run_key)
        run_state = card_state = "rescued_passed" if rescue else "passed"
    else:
        stopped = _require_stopped_failure(conn, past[7], role, run_key, reason)
        retryable = reason in REWORK_CODES or _CLI_EXIT.fullmatch(reason) is not None
        runtime_ms = (stopped.get("result") or {}).get("runtimeMs")
        worker_runs = conn.execute(
            "SELECT count(*) FROM dispatch_pool_runs WHERE task_id=? AND card_id=? AND rescue=0",
            (task_id, card["cardId"]),
        ).fetchone()[0]
        if rescue:
            refunded_rescues = conn.execute(
                "SELECT count(*) FROM dispatch_pool_runs WHERE task_id=? AND card_id=? AND rescue=1 "
                "AND outcome_state='queued' AND reason IN (?,?)",
                (task_id, card["cardId"], "headless_runner_interrupted", "headless_coordinator_interrupted"),
            ).fetchone()[0]
            if reason in _INTERRUPTED_REASONS and refunded_rescues < _MAX_INTERRUPTED_RECOVERIES:
                run_state, card_state = "queued", "failed_exhausted"
            else:
                run_state = card_state = "rescue_failed"
        elif reason == "pool_card_retry_requested":
            manual_used = conn.execute(
                "SELECT count(*) FROM dispatch_pool_runs WHERE task_id=? AND card_id=? AND rescue=0 "
                "AND reason='pool_card_retry_requested' AND outcome_state='queued'",
                (task_id, card["cardId"]),
            ).fetchone()[0]
            if manual_used < _MAX_MANUAL_RETRIES and worker_runs < 11:
                manual_retry_refund = True
                run_state = card_state = "queued"
            else:
                run_state = card_state = "failed_exhausted"
        else:
            if (verified_no_changes is True
                    and (reason in _INTERRUPTED_REASONS
                         or _quick_infra_failure(reason, past[8], ended, runtime_ms))):
                used = conn.execute(
                    "SELECT count(*) FROM dispatch_pool_runs WHERE task_id=? AND card_id=? AND infra_retry=1",
                    (task_id, card["cardId"]),
                ).fetchone()[0]
                infra = 1 if (used < max(3, len(card["eligibleRoles"])) and worker_runs < 11) else 2
            if reason in _INTERRUPTED_REASONS and infra == 0:
                interrupted_used = conn.execute(
                    "SELECT count(*) FROM dispatch_pool_runs "
                    "WHERE task_id=? AND card_id=? AND rescue=0 "
                    "AND reason IN ('headless_runner_interrupted','headless_coordinator_interrupted') "
                    "AND infra_retry=0 AND outcome_state='queued'",
                    (task_id, card["cardId"]),
                ).fetchone()[0]
                interrupted_refund = interrupted_used < _MAX_INTERRUPTED_RECOVERIES and worker_runs < 11
            can_requeue = worker_runs < 11 and (
                infra == 1 or interrupted_refund or (retryable and card["attempt"] < card["maxAttempts"])
            )
            run_state = card_state = "queued" if can_requeue else "failed_exhausted"
    card_role, card_reason, card_run = role, reason, run_key
    if rescue and run_state == "queued":
        prior = conn.execute(
            "SELECT role,reason,run_key FROM dispatch_pool_runs WHERE task_id=? AND card_id=? AND rescue=0 "
            "AND outcome_state='failed_exhausted' ORDER BY attempt DESC LIMIT 1",
            (task_id, card["cardId"]),
        ).fetchone()
        if not prior:
            raise ValueError("pool_stop_evidence_required")
        card_role, card_reason, card_run = prior
    if infra == 1 or interrupted_refund or manual_retry_refund:
        next_attempt = max(0, int(card["attempt"]) - 1)
    else:
        next_attempt = int(card["attempt"])
    conn.execute("UPDATE dispatch_pool_runs SET reason=?,commit_sha=?,receipt_id=?,outcome_state=?,ended_at=?,"
                 "infra_retry=?,verified_no_changes=? WHERE task_id=? AND run_key=?",
                 (reason, commit, receipt_id, run_state, ended, infra, 1 if infra == 1 else None, task_id, run_key))
    conn.execute("UPDATE dispatch_pool_cards SET state=?,role=?,reason=?,attempt=?,run_key=? WHERE task_id=? AND card_id=?",
                 (card_state, card_role, card_reason, next_attempt, card_run,
                  task_id, card["cardId"]))
    # Cascade-close downstream queued DAG dependents once any upstream card reaches a final unrescuable failure.
    if card_state in ("rescue_failed", "failed_exhausted"):
        _cascade_upstream_failures(conn, task_id, approved)
    return card_state


def projection(conn, task_id, approved):
    """Return card status without private run keys, paths, or runner output."""
    cards = _ordered_cards(conn, task_id, approved)
    passed = sum(card["state"] in PASS_STATES for card in cards)
    failed = sum(card["state"] in ("failed_exhausted", "rescue_failed", "blocked_non_retryable") for card in cards)
    lead = approved.get("leadRole", "codex")
    exclusions = excluded_roles_map(conn, task_id)
    attempted = _rescue_attempted(conn, task_id)
    circuit = _rescue_circuit_tripped(conn, task_id, lead)
    skip = {}
    if approved["rescueByLead"]:
        for card in cards:
            cid = card["cardId"]
            if card["state"] != "failed_exhausted":
                continue
            if card["reasonCode"] in ("verify_hook_config_invalid", "upstream_dependency_failed"):
                skip[cid] = card["reasonCode"]
            elif lead in exclusions.get(cid, set()):
                skip[cid] = "lead_excluded_by_card"
            elif circuit:
                skip[cid] = "lead_rescue_circuit_tripped"
            elif card["rescueSkip"] == "lead_offline_or_unconfigured":
                skip[cid] = card["rescueSkip"]
    awaiting_rescue = (approved["rescueByLead"] and any(
        _rescue_eligible(card, attempted) and card["cardId"] not in skip for card in cards
    ))
    terminal = passed + failed == len(cards) and not awaiting_rescue
    runs = {row[0]: (row[1], row[2]) for row in conn.execute(
        "SELECT run_key,started_at,ended_at FROM dispatch_pool_runs WHERE task_id=?", (task_id,)
    )}
    return {
        "cards": [
            {key: card[key] for key in ("cardId", "title", "assignedRole", "state", "attempt",
                                       "maxAttempts", "reasonCode", "eligibleRoles")}
            | ({"rescueSkippedReason": skip[card["cardId"]]} if card["cardId"] in skip else {})
            | ({"dependsOn": list(card["dependsOn"])} if card.get("dependsOn") else {})
            | {"handedBack": card["state"] in PASS_STATES,
               "rescuedByLead": card["state"] in ("rescuing", "rescued_passed", "rescue_failed"),
               "attemptCount": card["attempt"],
               "pathCount": len(card["paths"]),
               "startedAt": runs.get(card["runKey"], (None, None))[0],
               "endedAt": runs.get(card["runKey"], (None, None))[1]}
            for card in cards
        ],
        "passedCount": passed, "failedCount": failed, "totalCards": len(cards),
        "terminal": terminal, "partialSuccess": terminal and 0 < passed < len(cards),
        "canCollect": bool(terminal and passed and (not failed or approved["allowPartialAcceptance"])),
    }


def final_material(conn, task_id, approved):
    """Build canonical batch facts for independent approval, in a pinned ledger read."""
    if not conn.in_transaction:
        raise ValueError("pool_snapshot_transaction_required")
    public = projection(conn, task_id, approved)
    if not public["canCollect"]:
        raise ValueError("pool_not_collectable")
    results = []
    history = []
    lead = approved.get("leadRole", "codex")
    columns = _run_column_names(conn)
    infra_column = "r.infra_retry" if "infra_retry" in columns else "0"
    clean_column = "r.verified_no_changes" if "verified_no_changes" in columns else "NULL"
    all_cards = _ordered_cards(conn, task_id, approved)
    state_by_id = {c["cardId"]: c["state"] for c in all_cards}
    for card in all_cards:
        rounds = conn.execute(
            "SELECT r.attempt,r.rescue,r.role,r.run_key,r.execution_task_id,r.outcome_state,r.reason,"
            f"a.worktree_json,a.native_delivery_json,{infra_column},r.started_at,r.ended_at,{clean_column} FROM dispatch_pool_runs r "
            "JOIN attempts a ON a.task_id=r.execution_task_id AND a.role=r.role AND a.attempt_no='1' "
            "WHERE r.task_id=? AND r.card_id=? ORDER BY r.rescue,r.attempt", (task_id, card["cardId"]),
        ).fetchall()
        if (card["state"] == "failed_exhausted"
                and card["reasonCode"] == "upstream_dependency_failed"
                and card["attempt"] == 0 and card["assignedRole"] is None and card["runKey"] is None):
            deps = card.get("dependsOn") or ()
            if (rounds or not deps
                    or not any(state_by_id.get(dep) in _RED for dep in deps)):
                raise ValueError("pool_run_history_changed")
            history.append([card["cardId"], "upstream_dependency_failed"])
            results.append({
                "cardId": card["cardId"], "state": "failed_exhausted",
                "role": None, "attempt": 0, "paths": card["paths"],
                "reasonCode": "upstream_dependency_failed",
            })
            continue
        rescued = card["state"] in ("rescued_passed", "rescue_failed")
        worker_rounds = [row for row in rounds if not row[1]]
        rescue_rounds = [row for row in rounds if row[1]]
        free = sum(row[9] == 1 for row in worker_rounds)
        interrupted_free = sum(
            row[6] in _INTERRUPTED_REASONS and row[9] == 0 and row[5] == "queued"
            for row in worker_rounds
        )
        manual_free = sum(
            row[6] == "pool_card_retry_requested" and row[9] == 0 and row[5] == "queued"
            for row in worker_rounds
        )
        expected = [(number, 0) for number in range(1, card["attempt"] + free + interrupted_free + manual_free + 1)]
        expected.extend((number, 1) for number in range(1, len(rescue_rounds) + 1))
        terminal = (rescue_rounds or [None])[-1] if rescued else (worker_rounds or [None])[-1]
        free_limit = max(3, len(card["eligibleRoles"]))
        rescue_limit = min(11, _MAX_INTERRUPTED_RECOVERIES + _MAX_MANUAL_RETRIES + 1)
        if (not rounds or not worker_rounds or free > free_limit
                or interrupted_free > _MAX_INTERRUPTED_RECOVERIES
                or manual_free > _MAX_MANUAL_RETRIES
                or (rescued and not (1 <= len(rescue_rounds) <= rescue_limit))
                or (not rescued and rescue_rounds and (
                    card["state"] != "failed_exhausted" or len(rescue_rounds) > _MAX_INTERRUPTED_RECOVERIES
                    or any(row[5] != "queued" or row[6] not in _INTERRUPTED_REASONS for row in rescue_rounds)))
                or card["attempt"] > card["maxAttempts"]
                or [tuple(row[:2]) for row in rounds] != expected
                or terminal is None or tuple(terminal[2:4]) != (card["assignedRole"], card["runKey"])
                or terminal[5] != card["state"]):
            raise ValueError("pool_run_history_changed")
        if rescued and (worker_rounds[-1][5] != "failed_exhausted"
                        or worker_rounds[-1][6] == "verify_hook_config_invalid"):
            raise ValueError("pool_run_history_changed")
        refunded = 0
        for index, row in enumerate(rounds):
            number, rescue, role, run, execution, outcome, reason, worktree, delivery, infra, started, ended, clean = row
            if infra:
                runtime_ms = (json.loads(delivery).get("result") or {}).get("runtimeMs")
                if (rescue or not (reason in _INTERRUPTED_REASONS or _quick_infra_failure(reason, started, ended, runtime_ms))
                        or infra == 1 and (outcome != "queued" or refunded >= free_limit or clean != 1)
                        or infra == 2 and refunded != free_limit):
                    raise ValueError("pool_run_history_changed")
                refunded += infra == 1
            if (role not in ((lead,) if rescue and approved["rescueByLead"] else
                             card["eligibleRoles"] if not rescue else ())
                    or not _EXECUTION_TASK.fullmatch(execution)
                    or not _RUN.fullmatch(run)):
                raise ValueError("pool_run_history_changed")
            if row is not terminal:
                expected_outcome = "failed_exhausted" if rescued and index == len(worker_rounds) - 1 else "queued"
                if outcome != expected_outcome:
                    raise ValueError("pool_run_history_changed")
                if rescue and reason not in (*_INTERRUPTED_REASONS, "pool_card_retry_requested"):
                    raise ValueError("pool_run_history_changed")
                _require_stopped_failure(conn, execution, role, run, reason)
            evidence = [worktree, delivery] + ([infra, started, ended] if infra else [])
            if infra == 1:
                evidence.append({"verifiedNoChanges": True})
            history.append([card["cardId"], *row[:7], digest(evidence)])
        item = {"cardId": card["cardId"], "state": card["state"], "role": card["assignedRole"],
                "attempt": card["attempt"], "paths": card["paths"]}
        if card["state"] in PASS_STATES:
            run = conn.execute(
                "SELECT execution_task_id,commit_sha,receipt_id,outcome_state,role,rescue "
                "FROM dispatch_pool_runs WHERE task_id=? AND card_id=? AND run_key=?",
                (task_id, card["cardId"], card["runKey"]),
            ).fetchone()
            rescue = card["state"] == "rescued_passed"
            if (not run or run[3] != card["state"] or run[4] != card["assignedRole"] or run[5] != int(rescue)
                    or not run[0] or not run[1] or not run[2]):
                raise ValueError("pool_handback_evidence_changed")
            review, worktree, artifacts, content_sha = _require_handback(
                conn, run[0], approved, run[4], run[2], run[1], card["runKey"],
            )
            artifacts = json.loads(artifacts)
            if (not isinstance(artifacts, list) or len(artifacts) != 1 or not isinstance(artifacts[0], dict)
                    or not _RUN.fullmatch(str(artifacts[0].get("sha256"))) or not _RUN.fullmatch(str(content_sha))):
                raise ValueError("pool_handback_evidence_changed")
            item.update(executionTaskId=run[0], runKey=card["runKey"], commit=run[1],
                        handbackId=run[2], reviewId=review, artifactSha256=artifacts[0]["sha256"],
                        contentSha256=content_sha, worktreeDigest=digest(json.loads(worktree)))
        else:
            run = conn.execute(
                "SELECT execution_task_id,role,reason,outcome_state FROM dispatch_pool_runs "
                "WHERE task_id=? AND card_id=? AND run_key=?", (task_id, card["cardId"], card["runKey"]),
            ).fetchone()
            if (not run or not run[0] or tuple(run[1:]) !=
                    (card["assignedRole"], card["reasonCode"], card["state"])):
                raise ValueError("pool_stop_evidence_required")
            _require_stopped_failure(conn, run[0], run[1], card["runKey"], run[2])
            item.update(reasonCode=run[2], executionTaskId=run[0], runKey=card["runKey"])
        results.append(item)
    return {"taskId": task_id, "approvalDigest": digest(approved), "baseCommit": approved["baseCommit"],
            "runHistoryDigest": digest(history),
            "partialSuccess": public["partialSuccess"], "cards": results}


def validate_final_material(material, task_id):
    """Validate a stored final card before interpreting its signed rows."""
    if (not isinstance(material, dict) or set(material) != {
            "taskId", "approvalDigest", "baseCommit", "runHistoryDigest", "partialSuccess", "cards",
            } or material["taskId"] != task_id or not _RUN.fullmatch(str(material["approvalDigest"]))
            or not _RUN.fullmatch(str(material["runHistoryDigest"]))
            or not _COMMIT.fullmatch(str(material["baseCommit"])) or type(material["partialSuccess"]) is not bool
            or not isinstance(material["cards"], list) or not 1 <= len(material["cards"]) <= 16):
        raise ValueError("pool_final_invalid")
    cascaded_keys = {"cardId", "state", "role", "attempt", "paths", "reasonCode"}
    keys = {"cardId", "state", "role", "attempt", "paths", "executionTaskId", "runKey"}
    passed = 0
    identities, executions, runs = set(), set(), set()
    for item in material["cards"]:
        if not isinstance(item, dict) or not CARD_ID.fullmatch(str(item.get("cardId"))) or item["cardId"] in identities:
            raise ValueError("pool_final_invalid")
        if (set(item) == cascaded_keys and item.get("state") == "failed_exhausted"
                and item.get("reasonCode") == "upstream_dependency_failed"
                and item.get("role") is None and item.get("attempt") == 0
                and type(item.get("attempt")) is int
                and isinstance(item.get("paths"), list) and 1 <= len(item["paths"]) <= 8
                and not any(normalize_exclusive_path(path) != path for path in item["paths"])):
            identities.add(item["cardId"])
            continue
        if (not keys <= item.keys()
                or not isinstance(item["role"], str) or item["role"] not in POOL_ROLES
                or type(item["attempt"]) is not int or not 1 <= item["attempt"] <= 3
                or not isinstance(item["paths"], list) or not 1 <= len(item["paths"]) <= 8
                or any(normalize_exclusive_path(path) != path for path in item["paths"])
                or not _EXECUTION_TASK.fullmatch(str(item["executionTaskId"])) or item["executionTaskId"] == task_id
                or item["executionTaskId"] in executions or not _RUN.fullmatch(str(item["runKey"]))
                or item["runKey"] in runs or not isinstance(item["state"], str)):
            raise ValueError("pool_final_invalid")
        identities.add(item["cardId"])
        executions.add(item["executionTaskId"])
        runs.add(item["runKey"])
        if item["state"] in PASS_STATES:
            if (set(item) != keys | {"commit", "handbackId", "reviewId", "artifactSha256", "contentSha256", "worktreeDigest"}
                    or not _COMMIT.fullmatch(str(item["commit"]))
                    or not re.fullmatch(r"R-[a-f0-9]{16}", str(item["handbackId"]))
                    or not re.fullmatch(r"V-[a-f0-9]{16}", str(item["reviewId"]))
                    or not all(_RUN.fullmatch(str(item[key])) for key in ("artifactSha256", "contentSha256", "worktreeDigest"))):
                raise ValueError("pool_final_invalid")
            passed += 1
        elif (set(item) != keys | {"reasonCode"} or item["state"] not in ("failed_exhausted", "rescue_failed")
              or _reason(item["reasonCode"])[0] is None):
            raise ValueError("pool_final_invalid")
    if not passed or material["partialSuccess"] != (passed < len(material["cards"])):
        raise ValueError("pool_final_invalid")


def _reason(value):
    from .headless_coordinator import public_reason

    if not public_reason(value):
        return None, None
    return value, _REASON_ZH.get(value, "执行待核" if not _CLI_EXIT.fullmatch(value) else "CLI 异常退出")


_LOCAL_PATH_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:[a-z]:[\\/]|\\\\)(?:[^\s\"'<>|`]+(?:\s+[^\s\"'<>|`]+(?=[\\/]|(?:\.[a-z0-9]{1,8}\b)))*)"
)


def _public_card_delivery(delivery_obj, sanitize_draft_text, redact_secrets_only, _publicize):
    """Project sanitized, objective delivery facts from a sealed attempt without touching Agent flow."""
    import unicodedata

    if not isinstance(delivery_obj, dict):
        return None
    out = {}
    raw_paths = delivery_obj.get("changedPaths")
    if isinstance(raw_paths, list):
        safe_files = []
        for item in raw_paths[:20]:
            if not isinstance(item, str):
                continue
            if any(unicodedata.category(ch).startswith("C") for ch in item):
                continue
            rel = item.strip().replace("\\", "/")
            if not rel or rel.startswith("/") or ".." in rel.split("/") or re.match(r"^[A-Za-z]:", rel):
                continue
            cleaned_rel = _publicize(redact_secrets_only(rel), {})
            if isinstance(cleaned_rel, str) and cleaned_rel and len(cleaned_rel) <= 180:
                safe_files.append(cleaned_rel)
        if safe_files:
            out["changedFiles"] = safe_files[:8]
            out["changedFileCount"] = len(safe_files)
    raw_count = delivery_obj.get("changedCount")
    if type(raw_count) is int and 0 < raw_count <= 100_000:
        out["changedFileCount"] = raw_count
    raw_stats = delivery_obj.get("diffStats")
    if isinstance(raw_stats, dict):
        f_cnt = raw_stats.get("files")
        ins = raw_stats.get("insertions")
        dels = raw_stats.get("deletions")
        if (type(f_cnt) is int and 0 <= f_cnt <= 100_000
                and type(ins) is int and 0 <= ins <= 10_000_000
                and type(dels) is int and 0 <= dels <= 10_000_000):
            out["diffStats"] = {"files": f_cnt, "insertions": ins, "deletions": dels}
    res = delivery_obj.get("result")
    if isinstance(res, dict):
        raw_model = res.get("actualModel")
        if (isinstance(raw_model, str) and 0 < len(raw_model.strip()) <= 120
                and not any(unicodedata.category(ch).startswith("C") for ch in raw_model)):
            pub_model = _publicize(redact_secrets_only(raw_model.strip()), {})
            if isinstance(pub_model, str) and pub_model.strip():
                out["actualModel"] = pub_model.strip()
        vp = res.get("verifyPassedCount")
        vr = res.get("verifyRequiredPassed")
        if type(vp) is int and 0 <= vp <= 32:
            out["verifyPassedCount"] = vp
        if type(vr) is int and 0 <= vr <= 32:
            out["verifyRequiredPassed"] = vr
        raw_summary = res.get("finalSummary")
        if isinstance(raw_summary, str) and raw_summary.strip():
            # Strip controls, redact secrets, scrub paths, and _publicize BEFORE truncating to 220 chars.
            normalized = re.sub(
                r"\s+", " ",
                "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in raw_summary),
            ).strip()
            cleaned = redact_secrets_only(normalized)
            cleaned = _LOCAL_PATH_RE.sub("[本机路径]", cleaned)
            cleaned = _publicize(cleaned, {})
            if isinstance(cleaned, str) and cleaned.strip():
                cleaned = re.sub(r"\s+", " ", cleaned).strip()
                if len(cleaned) > 220:
                    cut = cleaned[:219]
                    open_br = cut.rfind("[")
                    close_br = cut.rfind("]")
                    if open_br > close_br:
                        cut = cut[:open_br]
                    cleaned = cut.rstrip() + "…" if cut.rstrip() else ""
                if cleaned and redact_secrets_only(cleaned) == cleaned:
                    out["deliverySummary"] = cleaned
    return out or None


def public_timeline(conn, task_id, task_ref, approved=None, *, live_progress=None):
    """Public per-card timeline for a current or historical protected task."""
    from .core import ROLE_TITLES, parse_timestamp
    from .lead_router import sanitize_draft_text
    from .readable_diff import redact_secrets_only
    from .snapshot import _publicize
    from .verify_hooks import stored_verify_failure

    progress_map = live_progress if isinstance(live_progress, dict) else {}

    task = conn.execute("SELECT created_at,status,updated_at FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if not task:
        return None

    def timestamp(value):
        parsed = parse_timestamp(value) if isinstance(value, str) else None
        return int(parsed.timestamp() * 1000) if parsed else None

    created = timestamp(task[0])
    cancelled = task[1] == "cancelled"
    cards = []
    terminal = None
    role_health = {}
    if approved and "cards" in approved:
        _, _, role_health = _retry_history(conn, task_id)
        projected = projection(conn, task_id, approved)
        terminal = cancelled or projected["terminal"]
        skipped = {card["cardId"]: card["rescueSkippedReason"] for card in projected["cards"]
                   if "rescueSkippedReason" in card}
        has_warm = "warm_from_attempt" in _run_column_names(conn)
        warm_field = "r.warm_from_attempt" if has_warm else "NULL"
        for item in _ordered_cards(conn, task_id, approved):
            rows = conn.execute(
                "SELECT r.role,r.attempt,r.rescue,r.reason,r.commit_sha,r.outcome_state,r.started_at,r.ended_at,"
                f"a.state,a.native_delivery_json,h.created_at,{warm_field},r.run_key FROM dispatch_pool_runs r "
                "LEFT JOIN attempts a ON a.task_id=r.execution_task_id AND a.role=r.role AND a.attempt_no='1' "
                "LEFT JOIN receipts h ON h.task_id=a.task_id AND h.role=a.role AND h.attempt_no='1' "
                "AND h.kind='claim' AND h.state='accepted' WHERE r.task_id=? AND r.card_id=? "
                "ORDER BY r.rescue,r.attempt", (task_id, item["cardId"]),
            ).fetchall()
            runs = []
            card_live_progress = None
            card_delivery = None
            current = None
            current_commit = None
            for role, number, rescue, reason, commit, outcome, allocated, ended, phase, delivery, claim, warm_from, run_key in rows:
                delivery_obj = {}
                try:
                    parsed_delivery = json.loads(delivery or "{}")
                    if isinstance(parsed_delivery, dict):
                        delivery_obj = parsed_delivery
                except ValueError:
                    delivery_obj = {}
                blocked = not outcome and phase == "needs_verification"
                if blocked:
                    reason = (delivery_obj.get("diagnostic") or {}).get("reasonCode")
                code, label = _reason(reason)
                stopped = cancelled and not outcome
                run_status = ("blocked_non_retryable" if blocked or stopped else "rework_failed" if outcome == "queued" else outcome or
                              ("rescuing" if rescue else "executing"))
                if run_status in ("executing", "rescuing"):
                    lease_run_id = delivery_obj.get("run")
                    if isinstance(lease_run_id, str) and lease_run_id in progress_map:
                        card_live_progress = progress_map[lease_run_id]
                if run_status in PASS_STATES:
                    card_delivery = _public_card_delivery(
                        delivery_obj, sanitize_draft_text, redact_secrets_only, _publicize
                    )
                failure = stored_verify_failure(delivery_obj, code)
                runs.append({
                    **({"verifyFailure": failure} if failure and not stopped else {}),
                    "warmHandoff": warm_from is not None,
                    **({"warmHandoffFromAttempt": warm_from} if warm_from is not None else {}),
                    "attempt": number, "kind": "rescue" if rescue else "worker", "role": role,
                    "status": run_status,
                    "claimedAt": timestamp(allocated), "startedAt": timestamp(claim),
                    "endedAt": timestamp(task[2] if stopped else ended),
                    "reasonCode": "task_cancelled" if stopped else code, "reasonZh": "已取消" if stopped else label,
                })
                if run_key == item["runKey"]:
                    current, current_commit = runs[-1], commit
            last = current if current is not None else runs[-1] if runs else {}
            status = last.get("status") if last.get("status") == "blocked_non_retryable" else item["state"]
            cancelled_card = cancelled and item["state"] in ("queued", "executing", "rescuing")
            if cancelled_card:
                status = "blocked_non_retryable"
            title = redact_secrets_only(sanitize_draft_text(item["title"], max_chars=160))
            title = re.sub(r"(?i)(?<![a-z0-9])(?:[a-z]:[\\/]|\\\\)[^\r\n]+", "[本机路径]", title)
            item_code, item_label = _reason(item.get("reasonCode")) if not last.get("reasonCode") else (None, None)
            cards.append({
                "cardId": item["cardId"], "title": _publicize(sanitize_draft_text(title, max_chars=160), {}),
                "status": status, "assignedRole": item["assignedRole"], "eligibleRoles": item["eligibleRoles"],
                "attempt": item["attempt"], "maxAttempts": item["maxAttempts"],
                "rescueAttempted": any(run["kind"] == "rescue" for run in runs),
                "reasonCode": "task_cancelled" if cancelled_card else (last.get("reasonCode") or item_code),
                "reasonZh": "已取消" if cancelled_card else (last.get("reasonZh") or item_label),
                "createdAt": created, "claimedAt": last.get("claimedAt"), "startedAt": last.get("startedAt"),
                "endedAt": last.get("endedAt"),
                "commitSha": (current_commit if current is not None else rows[-1][4]) if rows and status in PASS_STATES else None,
                "pathCount": len(item["paths"]), "runs": runs,
                **({"rescueSkippedReason": skipped[item["cardId"]]} if item["cardId"] in skipped else {}),
                **({"verifyFailure": last["verifyFailure"]} if "verifyFailure" in last else {}),
                **({"liveProgress": card_live_progress} if card_live_progress and status in _ACTIVE else {}),
                **({"delivery": card_delivery} if card_delivery and status in PASS_STATES else {}),
            })
        mode = "dynamic_pool"
    else:
        mode = "legacy"
        for role, scope, phase, review, current, blocker in conn.execute(
                "SELECT role,write_scope,status,review_state,current_attempt,blocker "
                "FROM branches WHERE task_id=? ORDER BY role", (task_id,)):
            if scope == "scope:readonly":
                continue
            rows = conn.execute(
                "SELECT attempt_no,state,created_at,updated_at,worktree_json FROM attempts "
                "WHERE task_id=? AND role=? ORDER BY CAST(attempt_no AS INTEGER)", (task_id, role),
            ).fetchall()
            status = ("passed" if phase == "reviewed" and review == "accepted" else
                      "blocked_non_retryable" if phase in ("blocked", "rework", "cancelled", "stopped") else
                      "executing" if int(current or 0) else "queued")
            code, label = _reason(blocker)
            runs = [{
                "attempt": int(number), "kind": "worker", "role": role,
                "status": status if number == current else "blocked_non_retryable",
                "startedAt": timestamp(start), "endedAt": timestamp(end) if state in (
                    "handed_back", "needs_verification", "stopped", "cancelled") else None,
                "reasonCode": code if number == current else None, "reasonZh": label if number == current else None,
            } for number, state, start, end, _ in rows]
            last = runs[-1] if runs else {}
            commit = json.loads(rows[-1][4] or "{}").get("commit") if rows and status == "passed" else None
            cards.append({
                "cardId": role, "title": ROLE_TITLES.get(role, role), "status": status,
                "assignedRole": role if int(current or 0) else None, "eligibleRoles": [role],
                "attempt": int(current or 0), "maxAttempts": max(1, int(current or 0)), "rescueAttempted": False,
                "reasonCode": code, "reasonZh": label, "createdAt": created, "claimedAt": last.get("startedAt"),
                "startedAt": last.get("startedAt"), "endedAt": last.get("endedAt"),
                "commitSha": commit if isinstance(commit, str) and _COMMIT.fullmatch(commit) else None,
                "runs": runs,
            })
    counts = {"total": len(cards), "claimed": sum(bool(card["runs"]) for card in cards),
              "unclaimed": sum(card["status"] == "queued" for card in cards),
              "green": sum(card["status"] in PASS_STATES for card in cards),
              "red": sum(card["status"] in _RED for card in cards),
              "running": sum(card["status"] in _ACTIVE for card in cards),
              "rework": sum(card["status"] == "rescuing" or card["status"] == "executing" and card["attempt"] > 1
                            for card in cards)}
    claimed_roles = sorted({run["role"] for card in cards for run in card["runs"]})
    by_role = [{
        "role": role, "claimed": sum(any(run["role"] == role for run in card["runs"]) for card in cards),
        **{key: sum(card["assignedRole"] == role and card["status"] in states for card in cards)
           for key, states in (("green", PASS_STATES), ("red", _RED), ("running", _ACTIVE))},
    } for role in claimed_roles]
    ends = [run["endedAt"] for card in cards for run in card["runs"] if run["endedAt"] is not None]
    complete = terminal if terminal is not None else bool(cards and counts["green"] + counts["red"] == len(cards))
    return {"mode": mode, "taskRef": task_ref, "windowStartAt": created,
            "windowEndAt": max(ends, default=created) if complete else None,
            "terminal": complete, "allowPartialAcceptance": bool(approved and approved.get("allowPartialAcceptance")),
            "counts": counts, "byRole": by_role, "cards": cards, "roleHealth": role_health}
