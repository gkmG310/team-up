"""One isolated Windows original-session Codex final-acceptance pilot."""
from __future__ import annotations

import base64
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import subprocess
import time
import traceback

INSTALL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(INSTALL / "src"))

from trisession import cli
from trisession.adapters import build_registry
from trisession.admin_auth import (call_admin_pipe, canonical_json, get_current_windows_token_identity,
                                 matches_service_worker_identity, sign_operation_grant)
from trisession.core import Service, DomainError, canonical_identity, digest
from trisession.intent_signing import EnrolledReceiptSigner, verify_receipt
from trisession.shared_final import FINAL_APPROVAL_TTL_SECONDS

ISSUER = "codex-independent-pilot"
SEED = "pilot-controller-setup"
HEX = re.compile(r"[0-9a-f]{64}")
TAG = re.compile(r"[0-9a-f]{8}")


def read(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def write(p, value):
    with p.open("x", encoding="utf-8") as f:
        json.dump(value, f, indent=2, ensure_ascii=True)


def journaled_shared_sign(journal_dir, request_id, statement, *, sign_once, verify_signature,
                          submit_once, readback, verify_journal=None):
    """At-most-once signing/submission for one protected shared acceptance.

    Caller must validate the signer token, the directory ACL and its ancestors,
    and the live statement before entering.  A started operation with unknown
    outcome is never repeated.  Files are retained for explicit recovery.
    """
    from trisession.lifecycle import _exclusive_lock_handle

    directory = Path(journal_dir)
    if (not directory.is_absolute() or not directory.is_dir()
            or not isinstance(request_id, str) or not re.fullmatch(r'final-[a-f0-9]{24}', request_id)
            or not isinstance(statement, dict) or not re.fullmatch(r'[a-f0-9]{32}', str(statement.get('nonce', '')))):
        raise ValueError('invalid protected signer journal input')
    payload = canonical_json(statement).encode('utf-8')
    statement_hash = hashlib.sha256(payload).hexdigest()
    nonce_hash = hashlib.sha256(statement['nonce'].encode('ascii')).hexdigest()
    path = directory / ('sign-journal-' + request_id + '.json')
    lock = directory / ('sign-journal-' + request_id + '.lock')

    def publish(value, *, create=False):
        raw = canonical_json(value).encode('utf-8')
        target = path if create else directory / (path.name + '.' + secrets.token_hex(12) + '.tmp')
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if not create:
            os.replace(target, path)
        if verify_journal is not None and not verify_journal(path):
            raise PermissionError('signer journal file is not protected')

    def status():
        result = readback()
        if not isinstance(result, dict):
            return 'unknown'
        if result.get('ok') is not True:
            return 'inactive' if result.get('code') in (
                'approval_expired', 'approval_rejected', 'approval_task_inactive') else 'unknown'
        if (result.get('state') in ('pending_human_approval', 'approved', 'historical_committed')
                and result.get('requestId') != request_id
                and re.fullmatch(r'final-[a-f0-9]{24}', str(result.get('requestId', '')))):
            return 'inactive'
        if (result.get('state') == 'historical_committed' and result.get('requestId') == request_id
                and result.get('consumedNonceSha256') == nonce_hash):
            return 'committed'
        if (result.get('state') == 'approved' and result.get('requestId') == request_id
                and result.get('statement') == statement):
            return 'uncommitted'
        return 'unknown'

    with _exclusive_lock_handle(lock):
        if not path.exists():
            current = status()
            if current == 'committed':
                return {'state': 'historical_committed'}
            if current == 'inactive':
                return {'state': 'approval_task_inactive'}
            if current != 'uncommitted':
                return {'state': 'needs_verification'}
            if (type(statement.get('expires_at')) not in (int, float) or not math.isfinite(statement['expires_at'])
                    or time.time() >= statement['expires_at']):
                return {'state': 'approval_expired'}
            data = {'version': 1, 'request_id': request_id, 'statement_sha256': statement_hash,
                    'nonce_sha256': nonce_hash, 'state': 'signing'}
            publish(data, create=True)
            signature = sign_once(payload)
            if not isinstance(signature, str) or not verify_signature(payload, signature):
                raise ValueError('signer result could not be verified')
            data = {**data, 'state': 'signed', 'statement': statement,
                    'signature': signature, 'submission': 'not_started'}
            publish(data)
        else:
            if verify_journal is not None and not verify_journal(path):
                raise PermissionError('signer journal file is not protected')
            data = json.loads(path.read_text(encoding='utf-8'))
            if (not isinstance(data, dict) or data.get('version') != 1 or data.get('request_id') != request_id
                    or data.get('statement_sha256') != statement_hash or data.get('nonce_sha256') != nonce_hash):
                raise ValueError('signer journal does not match the frozen statement')
        if data.get('state') == 'signing':
            return {'state': 'sign_outcome_unknown'}
        if (data.get('state') not in ('signed', 'submitted') or not isinstance(data.get('signature'), str)
                or data.get('statement') != statement):
            raise ValueError('signer journal state is invalid')
        if not verify_signature(payload, data['signature']):
            raise ValueError('saved signature could not be verified')
        current = status()
        if current == 'committed':
            if data['state'] != 'submitted':
                publish({**data, 'state': 'submitted', 'submission': 'finished'})
            return {'state': 'historical_committed'}
        if data['state'] == 'submitted' or data.get('submission') != 'not_started':
            return {'state': 'needs_verification'}
        if current == 'inactive':
            return {'state': 'approval_task_inactive'}
        if current != 'uncommitted':
            return {'state': 'needs_verification'}
        if (type(statement.get('expires_at')) not in (int, float) or not math.isfinite(statement['expires_at'])
                or time.time() >= statement['expires_at']):
            return {'state': 'approval_expired'}
        # Persist before the external call: a lost response must never trigger resend.
        data = {**data, 'submission': 'started'}
        publish(data)
        submit_once({**statement, 'signature': data['signature']})
        if status() != 'committed':
            return {'state': 'needs_verification'}
        publish({**data, 'state': 'submitted', 'submission': 'finished'})
        return {'state': 'historical_committed'}


def protected_write(p, value):
    """Publish a completed High IL decision with an Administrators group owner."""
    temp = p.with_name(p.name + "." + secrets.token_hex(8) + ".tmp")
    try:
        write(temp, value)
        icacls = Path(os.environ["WINDIR"]) / "System32" / "icacls.exe"
        subprocess.run([str(icacls), str(temp), "/setowner", "*S-1-5-32-544", "/Q"],
                       check=True, capture_output=True, timeout=5)
        os.rename(temp, p)
    finally:
        temp.unlink(missing_ok=True)


def sha(data):
    return hashlib.sha256(data).hexdigest()


from trisession.shared_final import (shared_final_summary_from_snapshot, build_shared_final_card,
                                   verify_shared_final_decision)


def launch_paths(root, public):
    return root / "state", root / "private", root / "decisions", public / "connection.json"


def prepare(root, public, target_path, tag, coordinator_sid, signer_sid, admin_sid, key_name, public_key):
    if not TAG.fullmatch(tag) or len({coordinator_sid, signer_sid, admin_sid}) != 3:
        raise ValueError("invalid pilot account separation")
    target = read(target_path)
    if (set(target) != {"sessionId", "sessionSha", "cliVersion", "identityEvidenceSha"}
            or not isinstance(target["sessionId"], str)
            or sha(target["sessionId"].encode()) != target["sessionSha"]
            or not HEX.fullmatch(target["identityEvidenceSha"])):
        raise ValueError("invalid original-session target")
    state, private, decisions, conn = launch_paths(root, public)
    host, session = canonical_identity("codex-desktop", target["sessionId"])
    fp = sha(bytes.fromhex(public_key))
    session_digest = digest({"host": host, "session_id": session})
    pipe = "teamup-r9-codex-final-" + tag
    secret = secrets.token_hex(32)
    deployment = {
        "deployment_id": "DEP-CODEX-FINAL-" + tag,
        "ledger_instance_id": "LEDGER-CODEX-FINAL-" + tag,
        "state_root": str(state), "protected_config_root": str(private),
        "protected_config_owner_sids": ["S-1-5-32-544"],
        "service_sid": coordinator_sid, "service_sid_mode": "token_user",
        "acceptor_client_sid": signer_sid,
        "allowed_admin_sids": [admin_sid], "allowed_mcp_client_sids": [],
        "trusted_issuers": {
            SEED: {"allowed_roles": ["codex"], "key_material": secret, "fingerprint_sha256": sha(secret.encode())},
            ISSUER: {"allowed_roles": ["codex"], "fingerprint_sha256": fp,
                     "acceptor_p256": public_key, "acceptor_session_sha256": session_digest},
        },
        "allowed_material_fingerprints": [fp],
        "coordinator_pipe": rf"\\.\pipe\{pipe}", "pipe_io_timeout_sec": 5,
    }
    write(private / "deployment.json", deployment)
    write(private / "target.json", target)
    write(conn, {
        "pipe": pipe, "coordinatorSid": coordinator_sid, "signerSid": signer_sid,
        "keyName": key_name, "keyPublic": public_key, "fingerprint": fp,
        "sessionDigest": session_digest, "sessionSha": target["sessionSha"],
        "deploymentId": deployment["deployment_id"], "ledgerId": deployment["ledger_instance_id"],
    })


def seed(root, public):
    state, private, _, conn = launch_paths(root, public)
    dep = read(private / "deployment.json")
    target = read(private / "target.json")
    c = read(conn)
    token = get_current_windows_token_identity()
    if not matches_service_worker_identity(token, c["coordinatorSid"], production=False):
        raise PermissionError("coordinator token does not match")
    os.environ.pop("TRISESSION_ALLOW_REAL_DELIVERY", None)
    srv = Service(state, build_registry(state, private, mode="native"), source="real", coordinator_service=True)
    if srv.store.rows("tasks"):
        raise RuntimeError("final pilot requires a new ledger")

    def grant(action, task=""):
        srv.set_operation_grant(sign_operation_grant(
            secret=dep["trusted_issuers"][SEED]["key_material"], issuer_id=SEED, role="codex",
            action=action, ledger_id=c["ledgerId"], deployment_id=c["deploymentId"],
            control_generation=1, binding_generation=str((srv.binding("codex") or {}).get("generation") or "0"),
            task_id=task,
        ))

    workspace = root / "work"
    grant("bind")
    binding = srv.bind(
        role="codex", harness="codex", host="codex-desktop", session_id=target["sessionId"],
        account="local-desktop-final-pilot", workspace=str(workspace), host_version=target["cliVersion"],
        transport="self", verified=True, evidence={
            "method": "native-codex-hook-and-desktop-readback", "host": "codex-desktop",
            "session_id": target["sessionId"], "host_version": target["cliVersion"],
            "checked_at": datetime.now(timezone.utc).isoformat(),
        },
    )["binding"]
    grant("create_task")
    task = srv.create_task(title="Codex isolated final acceptance pilot", plan=[
        {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
    ])["task"]["task_id"]
    grant("dispatch", task)
    srv.dispatch(task_id=task, roles=["codex"])
    attempt = srv.attempt(task, "codex", 1)
    if attempt["state"] != "delivered":
        raise RuntimeError("local self attempt did not reach delivered")
    artifact = workspace / "pilot-final.txt"
    artifact.write_bytes(("TEAMUP-CODEX-FINAL\n" + target["identityEvidenceSha"] + "\n").encode("ascii"))
    item = {"path": str(artifact), "sha256": sha(artifact.read_bytes())}
    hb = srv.handback(task_id=task, role="codex", attempt_no=1, handback_state="final",
                      summary="Pilot fixture with frozen original-session identity evidence",
                      run_no=1, assertions=[{"name": "fixture content fixed", "passed": True}],
                      evidence=[item], artifacts=[item], authorized_roots=[str(workspace)])
    grant("review", task)
    srv.review(task_id=task, role="codex", decision="accept", attempt_no=1, handback_id=hb["receipt"]["receipt_id"])
    with srv.store.connect() as db:
        evidence_sha = srv._acceptance_evidence_digest(db, task)
    write(public / "ready" / "ready.json", {
        "taskId": task, "attempt": 1, "bindingGeneration": str(binding["generation"]),
        "evidenceSha256": evidence_sha, "artifactSha256": item["sha256"],
        "identityEvidenceSha256": target["identityEvidenceSha"], "readyAt": time.time(),
    })
    return cli.main(["--source","real","--mode","native","--config-dir",str(private),
                     "--state-dir",str(state),"coordinator-serve","--pipe-name",dep["coordinator_pipe"]])


def call(c, payload):
    return call_admin_pipe(c["pipe"], payload, timeout_sec=10,
                           expected_server_sid=c["coordinatorSid"], require_server_identity=True)


def shared_sign_once(c, task_id, journal_dir):
    """Execute one shared final grant using a caller-verified protected descriptor.

    The launcher must load and authenticate the descriptor itself. This function
    is not a CLI entry point and does not create accounts, keys, or permissions.
    """
    from trisession.admin_auth import SIX_DEPLOYMENT_RE, verify_protected_path

    token = get_current_windows_token_identity()
    directory = Path(journal_dir)
    if (not isinstance(c, dict) or not isinstance(task_id, str) or not task_id or len(task_id) > 128
            or not matches_service_worker_identity(token, c.get('signerSid', ''),
                                                   production=str(c.get('deploymentId', '')).startswith('DEP-SIX-PROD-'))
            or not verify_protected_path(directory, service_sid=c.get('signerSid', ''), private=True, exact_trust=True)):
        raise PermissionError('shared signer identity or journal directory is unverified')
    public_key = str(c.get('keyPublic') or '')
    if (not re.fullmatch(r'[a-f0-9]{128}', public_key)
            or hashlib.sha256(bytes.fromhex(public_key)).hexdigest() != c.get('fingerprint')
            or not SIX_DEPLOYMENT_RE.fullmatch(str(c.get('deploymentId') or ''))
            or c.get('ledgerId') != c['deploymentId'].replace("DEP-", "LEDGER-", 1)
            or c.get('keyName') != 'teamup-codex-acceptor-' + c['deploymentId'][-8:]):
        raise ValueError('shared signer descriptor does not match the current deployment')

    def readback():
        return call(c, {'op': 'accept_intent', 'args': {'task_id': task_id}})

    intent = readback()
    if isinstance(intent, dict) and intent.get('ok') is True and intent.get('state') == 'pending_human_approval':
        return {'state': 'pending_human_approval', 'requestId': intent.get('requestId')}
    if (c['deploymentId'].startswith('DEP-SIX-PROD-') and isinstance(intent, dict)
            and intent.get('code') in ('approval_rejected', 'approval_expired', 'approval_task_inactive')):
        return {'state': intent['code']}
    if (not isinstance(intent, dict) or intent.get('ok') is not True
            or intent.get('state') not in ('approved', 'historical_committed')):
        return {'state': 'needs_verification'}
    request_id = intent.get('requestId')
    if not isinstance(request_id, str) or not re.fullmatch(r'final-[a-f0-9]{24}', request_id):
        raise ValueError('shared signer request ID is invalid')
    statement = intent.get('statement')
    if intent['state'] == 'historical_committed':
        path = directory / ('sign-journal-' + request_id + '.json')
        if not path.is_file() or not verify_protected_path(path, service_sid=c['signerSid'], private=True, exact_trust=True):
            return {'state': 'needs_verification'}
        statement = read(path).get('statement')
    if (not isinstance(statement, dict) or statement.get('issuer_id') != 'codex-independent'
            or statement.get('role') != 'codex' or statement.get('action') != 'accept_task'
            or statement.get('task_id') != task_id or statement.get('deployment_id') != c['deploymentId']
            or statement.get('ledger_id') != c['ledgerId'] or statement.get('root_generation') != 1
            or statement.get('material_sha256') != c['fingerprint']
            or statement.get('session_digest') != c.get('sessionDigest')):
        raise ValueError('shared signing statement differs from the enrolled identity')

    def sign_once(payload):
        with EnrolledReceiptSigner(c['keyName'], expected_service_sid=c['signerSid'],
                                   expected_public_key_hex=public_key, machine_key=True, endpoint_id='codex',
                                   production_service=c['deploymentId'].startswith('DEP-SIX-PROD-')) as key:
            return key.sign(payload)

    def submit_once(grant):
        return call(c, {'op': 'accept_task', 'args': {'task_id': task_id, 'actor': 'codex',
                                                     'acceptor_grant': grant}, 'grant': grant})

    return journaled_shared_sign(directory, request_id, statement, sign_once=sign_once,
                                 verify_signature=lambda payload, sig: verify_receipt(public_key, payload, sig),
                                 submit_once=submit_once, readback=readback,
                                 verify_journal=lambda path: verify_protected_path(
                                     path, service_sid=c['signerSid'], private=True, exact_trust=True))


def load_shared_signer_descriptor(root: Path, signer_sid: str) -> dict:
    """The signer can write its journal but cannot modify its own trust descriptor."""
    from trisession.admin_auth import (verify_protected_path, _path_access_is_protected,
                                      _TRUSTED_INSTALL_OWNERS, _MODIFY_RIGHTS)
    root = Path(root)
    config_dir = root / 'signer-config'
    config = config_dir / 'connection.json'
    anchors = set(_TRUSTED_INSTALL_OWNERS)
    if (not verify_protected_path(config, service_sid=signer_sid, private=True, exact_trust=True)
            or not _path_access_is_protected(config, anchors, _MODIFY_RIGHTS)
            or any(not _path_access_is_protected(path, anchors, _MODIFY_RIGHTS, include_inherited_targets=True)
                   for path in (root, config_dir))):
        raise PermissionError('shared signer descriptor or parent is writable by an untrusted identity')
    descriptor = read(config)
    if not isinstance(descriptor, dict) or descriptor.get('signerSid') != signer_sid:
        raise PermissionError('shared signer descriptor identity differs')
    return descriptor


def enroll(root, public):
    c = read(public / "connection.json")
    response = call(c, {
        "op": "enroll", "token_sha256": c["fingerprint"], "issuer_id": ISSUER,
        "deployment_id": c["deploymentId"], "ledger_instance_id": c["ledgerId"],
        "request_id": "codex-original-pilot-" + c["deploymentId"],
    })
    if not response.get("ok"):
        raise RuntimeError("enrollment rejected: " + str(response.get("code") or "unknown"))
    write(root / "enrollment.json", {"enrolled": True, "rootGeneration": 1, "fingerprint": c["fingerprint"]})


def stage(root, public, request_path):
    c = read(public / "connection.json")
    ready = read(public / "ready" / "ready.json")
    readback = read(request_path)
    fields = {"taskId", "attempt", "evidenceSha256", "sessionSha", "turnSha", "callSha",
              "hookMatch", "desktopMatch", "requestAt"}
    if (set(readback) != fields or readback["hookMatch"] is not True or readback["desktopMatch"] is not True
            or readback["taskId"] != ready["taskId"] or type(readback["attempt"]) is not int or readback["attempt"] != 1
            or readback["evidenceSha256"] != ready["evidenceSha256"]
            or readback["sessionSha"] != c["sessionSha"]
            or any(not isinstance(readback[k], str) or not HEX.fullmatch(readback[k]) for k in ("turnSha", "callSha"))
            or type(readback["requestAt"]) not in (float, int)
            or not ready["readyAt"] <= readback["requestAt"] <= time.time() < readback["requestAt"] + 240):
        raise ValueError("original-session terminal request is not bound to this fixture")
    card = {
        "requestId": "accept-" + readback["callSha"][:24],
        "displayedDigest": sha(canonical_json(readback).encode()),
        "host": "Codex Desktop", "sessionDigest": c["sessionDigest"][:16],
        "tool": "accept_task", "taskId": ready["taskId"], "attempt": 1,
        "bindingGeneration": ready["bindingGeneration"], "argsSha": ready["evidenceSha256"],
        "expiresAt": time.time() + 135,
        "artifacts": [{"name": "pilot-final.txt", "sha256": ready["artifactSha256"]}],
    }
    protected_write(root / "decisions" / "pending.json", {"card": card, "readback": readback})


def window(root):
    from trisession.windows_approval import protect_high_window
    from trisession.admin_auth import verify_protected_path

    protect_high_window(INSTALL)
    if not verify_protected_path(Path(__file__), exact_trust=True):
        raise PermissionError("unprotected acceptance window")
    sys.path.insert(0, str(INSTALL / "scripts"))
    from approval_window import run_window

    d = root / "decisions"

    def local(op, **args):
        pending = d / "pending.json"
        decided = d / "decision.json"
        if decided.is_file() or not pending.is_file():
            return {"ok": True, "requests": []} if op == "approval_pending" else {"state": "needs_verification"}
        case = read(pending)
        card = case["card"]
        if time.time() >= card["expiresAt"]:
            return {"ok": True, "requests": []} if op == "approval_pending" else {"state": "needs_verification"}
        if op == "approval_pending":
            return {"ok": True, "requests": [card]}
        if (op == "approval_decide" and args.get("decision") in ("approve", "reject")
                and args.get("request_id") == card["requestId"] and args.get("displayed_digest") == card["displayedDigest"]):
            state = "approved" if args["decision"] == "approve" else "rejected"
            protected_write(decided, {**case, "state": state, "decisionAt": time.time()})
            return {"state": state}
        return {"state": "needs_verification"}

    return run_window(local)


def sign(root, public):
    c = read(public / "connection.json")
    ready = read(public / "ready" / "ready.json")
    d = read(root / "decisions" / "decision.json")
    token = get_current_windows_token_identity()
    if not matches_service_worker_identity(token, c["signerSid"], production=False):
        raise PermissionError("independent signer token does not match")
    case, card = d["readback"], d["card"]
    if (d["state"] != "approved" or not d["decisionAt"] <= time.time() < card["expiresAt"]
            or card["displayedDigest"] != sha(canonical_json(case).encode())
            or card["taskId"] != ready["taskId"] or card["argsSha"] != ready["evidenceSha256"]):
        raise PermissionError("no high-integrity approval for this statement")
    task = ready["taskId"]
    intent = call(c, {"op": "accept_intent", "args": {"task_id": task}})
    statement = intent.get("statement") or {}
    expected = {
        "issuer_id": ISSUER, "role": "codex", "action": "accept_task", "ledger_id": c["ledgerId"],
        "deployment_id": c["deploymentId"], "control_generation": 1,
        "binding_generation": ready["bindingGeneration"], "task_id": task, "root_generation": 1,
        "material_sha256": c["fingerprint"], "session_digest": c["sessionDigest"],
        "evidence_sha256": ready["evidenceSha256"],
    }
    if (not intent.get("ok") or any(statement.get(k) != v for k, v in expected.items())
            or set(statement) != {*expected, "issued_at", "expires_at", "nonce"}
            or not statement["issued_at"] <= time.time() < statement["expires_at"]
            or not re.fullmatch(r"[0-9a-f]{32}", statement["nonce"])):
        raise ValueError("live acceptance statement did not match original request")
    signed_bytes = base64.b64decode(intent["canonical_b64"], validate=True)
    if signed_bytes != canonical_json(statement).encode():
        raise ValueError("signed bytes differ from verified canonical statement")
    with EnrolledReceiptSigner(c["keyName"], expected_service_sid=c["signerSid"],
                               expected_public_key_hex=c["keyPublic"], machine_key=True, endpoint_id="codex") as key:
        signature = key.sign(signed_bytes)
    if not verify_receipt(c["keyPublic"], signed_bytes, signature):
        raise ValueError("independent public verification rejected the signature")
    grant = {**statement, "signature": signature}

    def submit(g):
        return call(c, {"op": "accept_task", "args": {"task_id": task, "actor": "codex", "acceptor_grant": g}, "grant": g})

    negatives = {}
    for field, value in (("evidence_sha256", "0" * 64), ("binding_generation", "9"), ("session_digest", "0" * 64)):
        denied = submit({**grant, field: value})
        if denied.get("ok") or denied.get("code") != "codex_identity_unverified":
            raise RuntimeError("modified final statement not rejected")
        negatives[field] = denied["code"]
    applied = submit(grant)
    if not applied.get("ok") or not applied.get("applied") or applied.get("duplicate"):
        raise RuntimeError("final acceptance rejected: " + str(applied.get("code") or "unknown"))
    replay = submit(grant)
    if replay.get("ok") or replay.get("code") != "codex_identity_unverified":
        raise RuntimeError("used acceptance proof did not return a replay rejection")
    fresh = call(c, {"op":"accept_intent", "args":{"task_id":task}})
    if fresh.get("ok") or fresh.get("code") != "accept_intent_not_ready":
        raise RuntimeError("accepted task still exposes fresh grants")
    write(root / "signer-output" / "result.json", {
        "taskId": task, "applied": True, "distinctSignerSid": c["signerSid"] != c["coordinatorSid"],
        "signatureVerified": True, "statementSha256": sha(signed_bytes), "verifiedNonceSha256": sha(statement["nonce"].encode()),
        "evidenceSha256": statement["evidence_sha256"], "negativeFields": negatives,
        "replayCode": replay.get("code"), "replayDuplicate": replay.get("duplicate"),
        "freshIntentCode": fresh["code"],
    })


def verify(root, public, destination):
    r = read(root / "signer-output" / "result.json")
    ready = read(public / "ready" / "ready.json")
    token = get_current_windows_token_identity()
    if not token.is_admin or not token.elevated:
        raise PermissionError("independent ledger readback needs the high operator")
    with closing(sqlite3.connect((root/"state"/"real"/"hub.sqlite3").as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        row = db.execute("select acceptance_state from tasks where task_id=?", (ready["taskId"],)).fetchone()
        count = db.execute("select count(*) from events where task_id=? and type='task.accepted'",(ready["taskId"],)).fetchone()[0]
        nonces = db.execute("select nonce,proof_json from consumed_grants where action='accept_task'").fetchall()
    if (row != ("accepted",) or count != 1 or len(nonces) != 1
            or sha(nonces[0][0].encode()) != r["verifiedNonceSha256"]
            or sha((root/"work"/"pilot-final.txt").read_bytes()) != ready["artifactSha256"]):
        raise RuntimeError("independent final event, nonce, or artifact readback failed")
    proof = json.loads(nonces[0][1])
    c = read(public / "connection.json")
    grant = proof["grant"]
    signed_bytes = canonical_json({k: v for k, v in grant.items() if k != "signature"}).encode()
    decision = read(root / "decisions" / "decision.json")
    if (proof["public_key"] != c["keyPublic"] or sha(signed_bytes) != r["statementSha256"]
            or grant["task_id"] != ready["taskId"] or grant["session_digest"] != c["sessionDigest"]
            or grant["binding_generation"] != ready["bindingGeneration"] or grant["nonce"] != nonces[0][0]
            or grant["evidence_sha256"] != ready["evidenceSha256"] or grant["root_generation"] != 1
            or decision["state"] != "approved" or decision["card"]["argsSha"] != grant["evidence_sha256"]
            or not verify_receipt(c["keyPublic"], signed_bytes, grant["signature"])):
        raise RuntimeError("stored approval association or public signature did not verify")
    write(destination, {**r, "independentPublicVerification": True, "acceptedEvents": count,
                        "consumedNonces": len(nonces), "artifactSha256": ready["artifactSha256"]})


if __name__ == "__main__":
    mode, *args = sys.argv[1:]
    if mode in ('shared-sign', 'shared-sign-wait', 'shared-reapply'):
        from trisession.admin_auth import is_allowed_protected_data_root, verify_protected_path
        if len(args) not in ((2, 3) if mode == 'shared-reapply' else (2,)):
            raise SystemExit('shared signer requires a protected root and task ID')
        root, task_id = Path(args[0]), args[1]
        identity = get_current_windows_token_identity()
        signer_dir = root / 'signer-output'
        if (not root.is_absolute() or not is_allowed_protected_data_root(root.parent)
                or not re.fullmatch(r'TeamUpR9Six(?:Test|Prod)-[a-f0-9]{8}', root.name)
                or not matches_service_worker_identity(identity, identity.user_sid,
                                                       production=root.name.startswith('TeamUpR9SixProd-'))
                or not verify_protected_path(signer_dir, service_sid=identity.user_sid, private=True, exact_trust=True)):
            raise PermissionError('shared signer protected entry is unavailable')
        descriptor = load_shared_signer_descriptor(root, identity.user_sid)
        if mode == 'shared-sign':
            result = shared_sign_once(descriptor, task_id, signer_dir)
        elif mode == 'shared-sign-wait':
            deadline = time.monotonic() + FINAL_APPROVAL_TTL_SECONDS
            while True:
                result = shared_sign_once(descriptor, task_id, signer_dir)
                if result.get('state') != 'pending_human_approval' or time.monotonic() >= deadline:
                    break
                time.sleep(1)
            print(json.dumps(result, ensure_ascii=True))
            raise SystemExit(0 if result.get('state') == 'historical_committed' else 2)
        else:
            fields = {'task_id': task_id, 'reapply': True}
            if len(args) == 3:
                if not re.fullmatch(r'final-[a-f0-9]{24}', args[2]):
                    raise ValueError('invalid final request ID')
                fields['abandon_request_id'] = args[2]
            result = call(descriptor, {'op': 'accept_intent', 'args': fields})
            if not isinstance(result, dict) or result.get('state') != 'pending_human_approval':
                raise RuntimeError('shared reapplication was not prepared')
            result = {'state': result['state'], 'requestId': result.get('requestId')}
        print(json.dumps(result, ensure_ascii=True))
    elif mode == "prepare":
        prepare(*(Path(x) for x in args[:3]),*args[3:])
    elif mode == "window":
        root = Path(args[0])
        with (root/"window.log").open("x", encoding="utf-8") as fd:
            with redirect_stdout(fd), redirect_stderr(fd):
                try:
                    raise SystemExit(window(root))
                except Exception:
                    traceback.print_exc()
                    raise
    elif mode == "serve":
        root, public = map(Path,args)
        with (root/"state"/"serve.log").open("x",encoding="utf-8") as fd:
            with redirect_stdout(fd),redirect_stderr(fd):
                try:
                    raise SystemExit(seed(root,public))
                except Exception:
                    traceback.print_exc()
                    raise
    elif mode == "sign":
        root, public = map(Path,args)
        with (root/"signer-output"/"signer.log").open("x",encoding="utf-8") as fd:
            with redirect_stdout(fd),redirect_stderr(fd):
                try:
                    sign(root,public)
                except Exception:
                    traceback.print_exc()
                    raise
    elif mode in ("enroll","stage","verify"):
        globals()[mode](*(Path(x) for x in args))
    else:
        raise SystemExit("unknown pilot action")
