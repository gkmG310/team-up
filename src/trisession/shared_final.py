"""Read-only shared final evidence and approval value validation."""
from __future__ import annotations

import hashlib
import json
import re
import time

from .admin_auth import canonical_json
from .core import TERMINAL_TASK_STATES, Service, DomainError, canonical_identity, digest

HEX = re.compile(r"[0-9a-f]{64}")
FINAL_APPROVAL_TTL_SECONDS = 600


def sha(data):
    return hashlib.sha256(data).hexdigest()


def task_routing(conn, task_id, *, accepted_history=False):
    """Read the exact approved plan that may exempt a role from a worker attempt."""
    from .shared_task_start import approved_card

    try:
        card = approved_card(conn, task_id)
    except DomainError as exc:
        raise ValueError('approved start card is unavailable') from exc
    if not card:
        if accepted_history:
            raise ValueError('historical routing requires an approved start card')
        return 'codex', frozenset(), ''
    draft = card['draft']
    lead = draft.get('leadRole', 'codex')
    read_only = frozenset(row['participant'] for row in draft['plan'] if row['write_scope'] == 'scope:readonly')
    if lead not in Service.ALLOWED_CONTROLLERS or lead in read_only:
        raise ValueError('invalid approved lead')
    plan = conn.execute("SELECT plan_json,status,acceptance_state FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if not plan or json.loads(plan[0]) != draft['plan']:
        raise ValueError('approved task routing changed')
    if accepted_history:
        if (tuple(plan[1:]) != ('accepted', 'accepted') or not conn.in_transaction
                or conn.execute('PRAGMA query_only').fetchone()[0] != 1):
            raise ValueError('historical routing requires a read-only accepted snapshot')
    else:
        live = conn.execute("SELECT control_role,generation FROM control_state WHERE id=1").fetchone()
        binding = conn.execute("SELECT generation,revoked_at FROM bindings WHERE role=?", (lead,)).fetchone()
        if (not live or tuple(live) != (lead, card['controlGeneration'])
                or not binding or str(binding[0]) != card['bindingGeneration'] or binding[1]):
            raise ValueError('approved task routing changed')
    return lead, read_only, draft.get('blueprintDigest', '')


def validate_read_only_branch(conn, task_id, role):
    branch = conn.execute(
        "SELECT write_scope,current_attempt,status,review_state,handback_state FROM branches WHERE task_id=? AND role=?",
        (task_id, role)).fetchone()
    if (not branch or tuple(branch) != ('scope:readonly', '0', 'pending', 'pending', '')
            or conn.execute("SELECT 1 FROM attempts WHERE task_id=? AND role=? LIMIT 1", (task_id, role)).fetchone()
            or conn.execute("SELECT 1 FROM receipts WHERE task_id=? AND role=? AND kind IN ('claim','handback','review') LIMIT 1",
                            (task_id, role)).fetchone()):
        raise ValueError('read-only role has execution evidence')


def shared_final_summary_from_snapshot(conn, task_id, *, deployment_id, ledger_id, now=None,
                                       _internal_write_transaction=False):
    """Read the display rows and digest in one existing read-only transaction.

    The caller must independently validate the protected database path and
    transaction. The final acceptance transaction remains authoritative.
    """
    now = time.time() if now is None else now
    if (not conn.in_transaction or (conn.execute('PRAGMA query_only').fetchone()[0] != 1
                                    and _internal_write_transaction is not True)):
        raise ValueError('shared final summary requires a read-only transaction')
    meta = conn.execute('SELECT deployment_id,ledger_instance_id FROM ledger_meta WHERE id=1').fetchone()
    task = conn.execute('SELECT source,cancel_state,acceptance_state,plan_json,status FROM tasks WHERE task_id=?', (task_id,)).fetchone()
    plan = conn.execute('SELECT confirmed FROM plan_confirmations WHERE task_id=?', (task_id,)).fetchone()
    root = conn.execute('SELECT token_sha256,public_session_sha256,generation,revoked_at,issuer_id FROM acceptor_trust_root WHERE id=1').fetchone()
    binding = conn.execute("SELECT host,session_id,generation,transport,revoked_at FROM bindings WHERE role='codex'").fetchone()
    control = conn.execute('SELECT generation FROM control_state WHERE id=1').fetchone()
    active = conn.execute("SELECT 1 FROM messages WHERE task_id=? AND state IN ('queued','delivering','unknown') LIMIT 1", (task_id,)).fetchone()
    if (not meta or tuple(meta) != (deployment_id, ledger_id) or not task or task[0] != 'real'
            or (task[1] or 'none') != 'none' or task[2] == 'accepted' or task[4] in TERMINAL_TASK_STATES
            or not plan or type(plan[0]) is not int or plan[0] != 1 or active
            or not root or root[2] != 1 or root[3] or root[4] != 'codex-independent'
            or not binding or not binding[2] or binding[3] != 'self' or binding[4]
            or not control or type(control[0]) is not int or control[0] < 1):
        raise ValueError('shared final task is not ready')
    host, session = canonical_identity(binding[0], binding[1])
    if digest({'host': host, 'session_id': session}) != root[1]:
        raise ValueError('shared final codex binding differs from enrolled root')
    try:
        plan_entries = Service.normalize_plan(json.loads(task[3]))
    except (TypeError, ValueError, KeyError, DomainError) as exc:
        raise ValueError('shared final plan is invalid') from exc
    rows = conn.execute(
        'SELECT b.role,b.status,b.review_state,b.handback_state,b.current_attempt,a.state,a.worktree_json '
        'FROM branches b LEFT JOIN attempts a ON a.task_id=b.task_id AND a.role=b.role '
        'AND a.attempt_no=b.current_attempt WHERE b.task_id=? ORDER BY b.role', (task_id,),
    ).fetchall()
    from .shared_task_start import TOOLS, approved_card, has_policy
    from .pool_runtime import linked_run
    from .dispatch_pool import final_material

    if linked_run(conn, task_id):
        raise ValueError("internal pool execution has no independent final approval")
    policy = deployment_id.startswith('DEP-SIX-PROD-') and has_policy(conn, task_id)
    authorized = conn.execute("SELECT roles_json FROM task_preauthorizations WHERE task_id=?", (task_id,)).fetchone() if policy else None
    lead, read_only, blueprint_digest = task_routing(conn, task_id)
    authorized_roles = set(json.loads(authorized[0])) if authorized else set()
    card = approved_card(conn, task_id)
    pool_final = final_material(conn, task_id, card["draft"]) if card and "cards" in card["draft"] else None
    codex_worker = "codex" in authorized_roles and pool_final is None
    zcode_pin = ""
    if "zcode" in authorized_roles:
        zcode_pin = card.get("zcodePinDigest", "") if card else ""
        if not isinstance(zcode_pin, str) or not HEX.fullmatch(zcode_pin):
            raise ValueError("Z-Code final evidence lacks its approved pin")
    try:
        Service._require_six_host_plan(
            plan_entries,
            allow_subset=deployment_id.startswith('DEP-SIX-PROD-'),
            allow_codex_solo=codex_worker or pool_final is not None, lead_role=lead, allow_zcode=bool(zcode_pin),
        )
    except (TypeError, ValueError, KeyError, DomainError) as exc:
        raise ValueError('shared final plan is invalid') from exc
    roles = {row['participant'] for row in plan_entries}
    if len(rows) != len(roles) or {row[0] for row in rows} != roles:
        raise ValueError('shared final branches are incomplete')
    branches = []
    for role, status, review_state, handback_state, attempt, attempt_state, worktree_json in rows:
        if role in read_only:
            validate_read_only_branch(conn, task_id, role)
            continue
        if (status, review_state, handback_state, attempt_state) != ('reviewed', 'accepted', 'final', 'handed_back'):
            raise ValueError('shared final branch is not ready')
        try:
            attempt_no = int(attempt)
        except (ValueError, TypeError) as exc:
            raise ValueError('shared final attempt is invalid') from exc
        handback = conn.execute(
            "SELECT receipt_id,artifacts_json,evidence_json,assertions_json,refs,content_sha256 "
            "FROM receipts WHERE task_id=? AND role=? AND attempt_no=? "
            "AND kind='handback' AND state='accepted' ORDER BY created_at DESC,receipt_id DESC LIMIT 1",
            (task_id, role, str(attempt_no)),
        ).fetchone()
        review = conn.execute(
            "SELECT receipt_id FROM receipts WHERE task_id=? AND role=? AND attempt_no=? AND handback_id=? "
            "AND kind='review' AND state='accepted' ORDER BY created_at DESC,receipt_id DESC LIMIT 1",
            (task_id, role, str(attempt_no), handback[0] if handback else ''),
        ).fetchone()
        if not handback or not review:
            raise ValueError('shared final receipt is missing')
        commit, artifact = '', ''
        try:
            artifacts = json.loads(handback[1] or '[]')
            evidence = json.loads(handback[2] or '[]')
            assertions = json.loads(handback[3] or '[]')
            refs = json.loads(handback[4] or '{}')
            if (not isinstance(artifacts, list) or not isinstance(evidence, list)
                    or not isinstance(assertions, list) or not isinstance(refs, dict)
                    or digest({'evidence': evidence, 'artifacts': artifacts, 'assertions': assertions,
                               'refs': refs}) != handback[5]):
                raise ValueError('receipt content digest mismatch')
            worktree = json.loads(worktree_json or '{}')
            if not isinstance(worktree, dict):
                raise ValueError('invalid worktree')
            if role == 'codex' and (worktree.get('execution_origin') == 'headless_cli') != codex_worker:
                raise ValueError('codex handback differs from approved execution role')
            summary_only = role == lead and not (role == 'codex' and codex_worker)
            if summary_only and worktree:
                raise ValueError('summary has worker evidence')
            if summary_only and pool_final is not None and {
                    "name": "pool_digest_" + digest(pool_final), "passed": True,
            } not in assertions:
                raise ValueError("pool summary is not bound to the card manifest")
            if not summary_only:
                if not isinstance(worktree, dict) or not isinstance(artifacts, list) or len(artifacts) != 1:
                    raise ValueError('invalid artifact set')
                if refs.get('worktree') != worktree:
                    raise ValueError('worktree reference mismatch')
                commit, artifact = worktree.get('commit', ''), artifacts[0]['sha256']
        except (TypeError, ValueError, KeyError) as exc:
            raise ValueError('shared final artifact evidence is invalid') from exc
        branches.append({'role': role, 'attempt': attempt_no, 'handback_id': handback[0],
                         'review_id': review[0], 'commit_sha': commit, 'artifact_sha256': artifact})
        if worktree.get("execution_origin") == "headless_cli":
            branches[-1]["execution_origin"] = "headless_cli"
        if not summary_only and policy:
            used = dict(conn.execute("SELECT tool,approval_mode FROM task_policy_uses WHERE task_id=? AND role=?",
                                     (task_id, role)))
            if set(used) != set(TOOLS) or set(used.values()) - {"policy_preauthorized", "human_confirmed"}:
                raise ValueError('shared final task preauthorization uses are incomplete')
            modes = set(used.values())
            branches[-1]['approval_mode'] = modes.pop() if len(modes) == 1 else 'mixed'
    summary = {'deployment_id': deployment_id, 'ledger_id': ledger_id, 'task_id': task_id,
               'binding_generation': str(binding[2]), 'control_generation': control[0],
               'material_sha256': root[0], 'session_digest': root[1],
               'evidence_sha256': Service._acceptance_evidence_digest(conn, task_id),
               'expires_at': now + FINAL_APPROVAL_TTL_SECONDS, 'branches': branches}
    if lead != 'codex':
        summary['leadRole'] = lead
    if read_only:
        summary['readOnlyRoles'] = sorted(read_only)
    if blueprint_digest:
        summary['blueprintDigest'] = blueprint_digest
    if zcode_pin:
        summary['zcodePinDigest'] = zcode_pin
    if pool_final is not None:
        summary["poolFinal"] = pool_final
    build_shared_final_card(summary, now=now)
    return summary


def build_shared_final_card(summary, *, now=None):
    """Create a six-branch approval card from an independently read snapshot.

    This is a value validator, not an approval issuer; the caller must obtain
    the summary from a protected live ledger and protect the resulting decision.
    """
    import math
    from .admin_auth import SIX_DEPLOYMENT_RE
    now = time.time() if now is None else now
    keys = {'deployment_id', 'ledger_id', 'task_id', 'binding_generation', 'control_generation', 'material_sha256',
            'session_digest', 'evidence_sha256', 'expires_at', 'branches'}
    if not isinstance(summary, dict) or set(summary) - {'leadRole', 'blueprintDigest', 'readOnlyRoles', 'zcodePinDigest', 'poolFinal'} != keys:
        raise ValueError('shared final summary is incomplete')
    match = SIX_DEPLOYMENT_RE.fullmatch(str(summary['deployment_id']))
    codex_headless_card = any(
        isinstance(b, dict) and b.get('role') == 'codex' and b.get('execution_origin') == 'headless_cli'
        for b in (summary.get('branches') if isinstance(summary, dict) and isinstance(summary.get('branches'), list) else [])
    )
    lead = summary.get('leadRole', 'codex')
    read_only = summary.get('readOnlyRoles', [])
    if (lead not in Service.ALLOWED_CONTROLLERS or not isinstance(read_only, list)
            or any(not isinstance(role, str) for role in read_only)
            or sorted(set(read_only)) != read_only or lead in read_only
            or ('blueprintDigest' in summary and (not isinstance(summary['blueprintDigest'], str)
                                                  or not HEX.fullmatch(summary['blueprintDigest'])))
            or (set(summary) != keys and (not match or match[1] != 'PROD'))):
        raise ValueError('invalid approved task routing')
    pool_final = summary.get("poolFinal")
    if "poolFinal" in summary:
        from .dispatch_pool import validate_final_material

        validate_final_material(pool_final, summary["task_id"])
        if not summary.get("blueprintDigest") or lead != "codex" or not match or match[1] != "PROD":
            raise ValueError("invalid final pool routing")
    min_prod_branches = 1 if codex_headless_card or pool_final is not None else 2
    zcode_pin = summary.get("zcodePinDigest", "")
    if "zcodePinDigest" in summary and (not isinstance(zcode_pin, str) or not HEX.fullmatch(zcode_pin)):
        raise ValueError("Z-Code final evidence lacks its approved pin")
    max_prod_branches = 7 if zcode_pin else 6
    if (not match or summary['ledger_id'] != summary['deployment_id'].replace("DEP-", "LEDGER-", 1)
            or not isinstance(summary['task_id'], str)
            or not re.fullmatch(r'T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}', summary['task_id'])
            or not isinstance(summary['binding_generation'], str)
            or not re.fullmatch(r'[1-9][0-9]*', summary['binding_generation'])
            or type(summary['control_generation']) is not int or summary['control_generation'] < 1
            or not all(isinstance(summary[k], str) and HEX.fullmatch(summary[k]) for k in ('session_digest', 'evidence_sha256', 'material_sha256'))
            or type(summary['expires_at']) not in (int, float) or not math.isfinite(summary['expires_at'])
            or not now < summary['expires_at'] <= now + FINAL_APPROVAL_TTL_SECONDS
            or not isinstance(summary['branches'], list)
            or not (min_prod_branches <= len(summary['branches']) <= max_prod_branches if match[1] == 'PROD' else len(summary['branches']) == 6)):
        raise ValueError('shared final scope is invalid')
    roles = {'codex', 'dsh', 'kimiwork', 'opencode', 'kimicode', 'antigravity'}
    if zcode_pin:
        roles.add('zcode')
    items = []
    for branch in summary['branches']:
        if (not isinstance(branch, dict)
                or set(branch) - {'approval_mode', 'execution_origin'} != {'role', 'attempt', 'handback_id', 'review_id', 'commit_sha', 'artifact_sha256'}
                or ('execution_origin' in branch and (
                    match[1] != 'PROD' or branch['role'] not in ('antigravity', 'kimicode', 'codex', 'opencode', 'dsh', 'zcode')
                    or branch['execution_origin'] != 'headless_cli'))
                or (lead == 'antigravity' and (
                    (branch.get('role') == lead and 'execution_origin' in branch)
                    or (branch.get('role') == 'codex' and branch.get('execution_origin') != 'headless_cli')))
                or (branch.get('role') == 'codex' and branch.get('execution_origin') == 'headless_cli'
                    and branch.get('approval_mode') != 'policy_preauthorized')
                or (branch.get('role') == 'zcode' and (
                    branch.get('execution_origin') != 'headless_cli' or branch.get('approval_mode') != 'policy_preauthorized'))
                or ('approval_mode' in branch and (match[1] != 'PROD'
                                                   or (branch['role'] == lead and branch.get('execution_origin') != 'headless_cli')
                                                   or branch['approval_mode'] not in
                                                   ('policy_preauthorized', 'human_confirmed', 'mixed')))
                or not isinstance(branch['role'], str) or branch['role'] not in roles
                or type(branch['attempt']) is not int or branch['attempt'] < 1
                or any(not isinstance(branch[k], str) or not 0 < len(branch[k]) <= 128 for k in ('handback_id', 'review_id'))):
            raise ValueError('shared final branch is invalid')
        if branch['role'] != lead or branch.get('execution_origin') == 'headless_cli':
            if (not isinstance(branch['commit_sha'], str) or not re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})', branch['commit_sha'])
                    or not isinstance(branch['artifact_sha256'], str) or not HEX.fullmatch(branch['artifact_sha256'])):
                raise ValueError('shared final artifact is invalid')
        elif branch['commit_sha'] != '' or branch['artifact_sha256'] != '':
            raise ValueError('lead summary must not claim a worktree')
        items.append(dict(branch))
    actual_roles = {item['role'] for item in items}
    if (lead not in actual_roles or len(actual_roles) != len(items) or not set(read_only) <= roles - actual_roles
            or (pool_final is None and ("zcode" in actual_roles) != bool(zcode_pin))
            or (pool_final is not None and (actual_roles != {"codex"} or codex_headless_card))
            or (match[1] != 'PROD' and actual_roles != roles)):
        raise ValueError('shared final branch roles are incomplete')
    items.sort(key=lambda item: item['role'])
    card = {'requestId': 'final-' + sha(canonical_json(summary).encode())[:24],
            'host': 'Codex', 'sessionDigest': summary['session_digest'][:16], 'tool': 'accept_task',
            'taskId': summary['task_id'], 'attempt': 0, 'bindingGeneration': summary['binding_generation'],
            'argsSha': summary['evidence_sha256'], 'expiresAt': summary['expires_at'],
            'deploymentId': summary['deployment_id'], 'ledgerId': summary['ledger_id'],
            'controlGeneration': summary['control_generation'], 'signerFingerprint': summary['material_sha256'],
            'branches': items,
            'artifacts': [{'name': item['role'], 'attempt': item['attempt'], 'sha256': item['artifact_sha256'],
                           'commit': item['commit_sha'], 'handback': item['handback_id'],
                           'review': item['review_id'],
                           **({'approvalMode': item['approval_mode']} if 'approval_mode' in item else {}),
                           **({'executionOrigin': item['execution_origin']} if 'execution_origin' in item else {})}
                          for item in items]}
    for key in ('leadRole', 'blueprintDigest', 'readOnlyRoles', 'zcodePinDigest'):
        if key in summary:
            card[key] = summary[key]
    if pool_final is not None:
        card["poolFinal"] = pool_final
        card["artifacts"].extend({"name": item["cardId"], "attempt": item["attempt"],
                                  "source": "real", "approvalMode": "policy_preauthorized",
                                  "sha256": item["artifactSha256"], "commit": item["commit"],
                                  "handback": item["handbackId"], "review": item["reviewId"]}
                                 for item in pool_final["cards"] if item["state"] in ("passed", "rescued_passed"))
    card['displayedDigest'] = sha(canonical_json(card).encode())
    return card


def verify_shared_final_decision(decision, statement, *, now=None):
    """Check values only; caller must authenticate and consume approval exactly once."""
    import math
    now = time.time() if now is None else now
    if (not isinstance(decision, dict) or set(decision) != {'state', 'decisionAt', 'summary', 'card'}
            or decision['state'] != 'approved' or type(decision['decisionAt']) not in (int, float)
            or not math.isfinite(decision['decisionAt']) or decision['decisionAt'] > now
            or not isinstance(statement, dict)
            or set(statement) != {'issuer_id', 'role', 'action', 'deployment_id', 'ledger_id', 'task_id',
                                  'binding_generation', 'control_generation', 'root_generation', 'nonce',
                                  'issued_at', 'expires_at', 'material_sha256', 'session_digest', 'evidence_sha256'}):
        raise PermissionError('shared final approval is absent or invalid')
    try:
        card = build_shared_final_card(decision['summary'], now=now)
    except (KeyError, TypeError, ValueError) as exc:
        raise PermissionError('shared final summary is invalid') from exc
    if (decision['card'] != card or decision['decisionAt'] >= card['expiresAt']
            or statement.get('issuer_id') != 'codex-independent'
            or statement.get('role') != 'codex' or statement.get('action') != 'accept_task'
            or statement.get('deployment_id') != card['deploymentId'] or statement.get('ledger_id') != card['ledgerId']
            or statement.get('task_id') != card['taskId'] or statement.get('binding_generation') != card['bindingGeneration']
            or statement.get('session_digest') != decision['summary']['session_digest']
            or statement.get('evidence_sha256') != card['argsSha']
            or type(statement.get('control_generation')) is not int
            or statement['control_generation'] != card['controlGeneration']
            or statement.get('material_sha256') != card['signerFingerprint']
            or type(statement.get('root_generation')) is not int or statement['root_generation'] != 1
            or not isinstance(statement.get('nonce'), str) or not re.fullmatch(r'[a-f0-9]{32}', statement['nonce'])
            or type(statement.get('issued_at')) not in (int, float) or type(statement.get('expires_at')) not in (int, float)
            or not math.isfinite(statement['issued_at']) or not math.isfinite(statement['expires_at'])
            or not decision['decisionAt'] <= statement['issued_at'] <= now < statement['expires_at']
            or statement['expires_at'] - statement['issued_at'] > 60):
        raise PermissionError('shared final decision does not match the live statement')
