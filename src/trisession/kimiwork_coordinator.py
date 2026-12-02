"""Connect the Kimi Work hook protocol to the protected coordinator."""
from __future__ import annotations

from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

from .admin_auth import get_current_windows_token_identity, verify_medium_dsh_layout, verify_protected_path
from .approval import ApprovalQueue, MESSAGE_TOOLS, register_connection, require_medium_dsh
from .core import DomainError
from .intent_signing import EnrolledReceiptSigner, verify_receipt
from .kimiwork_bridge import INBOX_TOOL, RECEIPT_TOOL, VERIFY_TOOL, veto
from .kimiwork_intents import Binding, IntentError, IntentLedger, WRITE_TOOLS, receipt_bytes
from .mcp_server import EndpointError


def initialize_manual_runtimes(service, deployment):
    """Initialize and recover once. On failure the caller must discard the service."""
    hosts = ("kimiwork", "kimicode", "antigravity")
    slot = "_manual_runtimes" if deployment.get("shared_ledger_test") is True else "_kimiwork_runtime"
    try:
        if deployment.get("shared_ledger_test") is True:
            # Build first so a partially initialized endpoint set cannot be published.
            runtimes = {host: KimiWorkCoordinator(service, deployment, endpoint_id=host) for host in hosts}
        else:
            runtimes = KimiWorkCoordinator(service, deployment)
        setattr(service, slot, runtimes)
        return service.recover_manual_worktrees()
    except BaseException:
        # Recovery may have partially changed disk/ACL state; do not reuse old runtimes.
        setattr(service, slot, {} if slot == "_manual_runtimes" else None)
        raise


class KimiWorkCoordinator:
    """Only the isolated, protected Windows deployment may enable this runtime."""

    def __init__(self, service, deployment, *, endpoint_id=None):
        self.service = service
        hosts = [host for host in ("kimiwork", "kimicode", "antigravity") if deployment.get(host + "_manual") is not None]
        self.shared_ledger = deployment.get("shared_ledger_test") is True
        if self.shared_ledger:
            if endpoint_id not in hosts:
                raise PermissionError("A registered pilot endpoint is required")
            self.endpoint_id = endpoint_id
        else:
            if len(hosts) != 1 or endpoint_id is not None:
                raise PermissionError("Exactly one pilot host is required")
            self.endpoint_id, = hosts
        self.config_key = self.endpoint_id + "_manual"
        self.config = dict(deployment[self.config_key])
        self.service_sid = deployment["service_sid"]
        self.desktop_sid = deployment["dsh_medium_client_sid"]
        self.desktop_session = deployment["dsh_windows_session_id"]
        self.queue = service._approval_queue
        if (service.source != "real" or self.queue is None
                or not verify_medium_dsh_layout(deployment, service._deployment_config_path, service.root)):
            raise PermissionError("Kimi Work requires the protected Windows deployment")
        self.key = EnrolledReceiptSigner(
            self.config["key_name"], expected_service_sid=self.service_sid,
            expected_public_key_hex=self.config["public_key_hex"], machine_key=True, endpoint_id=self.endpoint_id,
            production_service=deployment.get("production_mode") is True,
        )
        with self.key:
            pass
        path = service.root / (self.endpoint_id + "-intents.sqlite")
        for item in (path, *(service.root / (path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))):
            if os.path.lexists(item) and not verify_protected_path(
                item, service_sid=self.service_sid, private=True, exact_trust=True,
            ):
                raise PermissionError("Kimi Work intent storage ACL is unverified")
        self.ledger = IntentLedger(path, sign=self._sign, resolve_attempt=self._resolve_for_post,
                                   execute=self._reject_direct_execution, allow_hook_registration=True)
        self.cards = {}

    @staticmethod
    def _reject_direct_execution(*_):
        raise IntentError("protected_approval_required")

    def _sign(self, payload):
        with self.key as signer:
            return signer.sign(payload)

    def matches_deployment(self, deployment):
        return (deployment.get("service_sid") == self.service_sid
                and deployment.get(self.config_key) == self.config
                and (deployment.get("shared_ledger_test") is True) == self.shared_ledger
                and (self.shared_ledger or all(
                    deployment.get(host + "_manual") is None for host in ("kimiwork", "kimicode", "antigravity")
                    if host != self.endpoint_id)))

    def _registered_server(self, caller, *, setup):
        server, _, _, _ = self.service._load_coordinator_mcp_tool(
            "list_mcp_tasks", {"op": "list_mcp_tasks", "endpoint_id": self.endpoint_id, "tool_args": {}},
            caller, approval_setup=setup, kimiwork_internal=True,
        )
        if server.endpoint.get("hostType") != self.endpoint_id:
            raise IntentError("binding_unverified")
        return server

    def headless_verification_endpoint(self, caller):
        """Return only the protected registration for the broker's live binding check."""
        if (caller is None or not self.shared_ledger or not self.service._production_mode
                or self.endpoint_id not in ("antigravity", "kimicode")):
            raise IntentError("binding_unverified")
        return self._registered_server(caller, setup=True).endpoint

    def server(self, caller, *, setup=False):
        if setup and caller is None:
            caller = get_current_windows_token_identity()
        server = self._registered_server(caller, setup=setup)
        if self.shared_ledger or self.endpoint_id in ("kimicode", "antigravity"):
            binding = self.service._mcp_binding(server.endpoint)
            native_host = {"antigravity": "antigravity-desktop", "kimicode": "kimi-code-desktop",
                           "kimiwork": "kimi-work-desktop"}[self.endpoint_id]
            if (binding.get("harness") != self.endpoint_id or binding.get("host") != native_host
                    or binding.get("host_version") != self.config["host_version"]
                    or hashlib.sha256(binding["session_id"].encode("utf-8")).hexdigest() != self.session_sha(binding)):
                raise IntentError("binding_unverified")
        return server

    def matches_attempt(self, server, binding, live, tool):
        if (live is None or server.endpoint["endpointId"] != self.endpoint_id
                or binding.get("harness") != self.endpoint_id or not self.service._same_attempt_target(live, binding)
                or int(live["attempt_no"]) != 1
                or json.loads(live["worktree_json"] or "{}").get("dispatch_mode") != "manual_wake"):
            return False
        origin = json.loads(live["worktree_json"] or "{}").get("execution_origin")
        if (origin == "headless_cli") != (getattr(server, "_protected_headless", False) is True):
            return False
        expected = "manual_awaiting_claim" if tool == "trisession_claim_task" else "claimed"
        return live["state"] == expected

    def _attempt(self, server, tool, args):
        task_id = args["taskId"]
        branch = self.service._mcp_branch(task_id, server.endpoint)
        binding = self.service._mcp_binding(server.endpoint)
        number = int(branch["current_attempt"] or 0)
        live = self.service.attempt(task_id, branch["role"], number) if number else None
        if not self.matches_attempt(server, binding, live, tool):
            raise IntentError("manual_attempt_unverified")
        return number

    def _resolve_for_post(self, _db, tool, args):
        return self._attempt(self.server(None, setup=True), tool, args)

    def session_sha(self, binding):
        if not (self.shared_ledger and getattr(self.service, "_production_mode", False) is True):
            return self.config["session_sha256"]
        from .shared_rebind import effective_session_sha

        deployment, _ = self.service._load_deployment()
        return effective_session_sha(self.service, deployment or {}, self.endpoint_id, binding)

    def credentials(self):
        initial = {key: self.config[key] for key in ("connection_id", "connection_proof")}
        if not (self.shared_ledger and getattr(self.service, "_production_mode", False) is True):
            return initial
        from .shared_rebind import committed

        deployment, _ = self.service._load_deployment()
        binding = self.service.binding(self.endpoint_id)
        with self.service.store.connect() as conn:
            request = committed(conn, deployment or {}, self.endpoint_id, binding)
        if not request:
            return initial
        # Secrets stay inside the coordinator. Derive a new stable credential
        # after restart; the old proof store entries retain their former epoch.
        proof = hmac.new(initial["connection_proof"].encode("ascii"), request.encode("ascii"),
                         hashlib.sha256).hexdigest()
        return {"connection_id": request, "connection_proof": proof}

    def _register_initial_connection(self, server):
        # A configured generation is enrolled once. Expiry and revocation stay effective.
        credentials = self.credentials()
        connection_id = credentials["connection_id"]
        with closing(sqlite3.connect(server.proof_db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE name='trusted_connections'").fetchone()
            exists = table and db.execute(
                "SELECT 1 FROM trusted_connections WHERE connection_id=?", (connection_id,),
            ).fetchone()
        if not exists:
            register_connection(server, connection_id=connection_id, credential_sha=hashlib.sha256(
                credentials["connection_proof"].encode("ascii")).hexdigest())

    def _binding(self, server):
        row = self.service._mcp_binding(server.endpoint)
        return Binding(self.endpoint_id, int(row["generation"]), hashlib.sha256(
            server.endpoint["sessionId"].encode("utf-8")).hexdigest())

    def handle(self, req, caller):
        op = req["op"]
        fields = {"op", "tool_name", "tool_args"}
        if op != "kimiwork_stage":
            fields.update(("session_id", "host_call_id"))
            if self.endpoint_id == "kimicode":
                fields.add("host_cwd")
        antigravity = self.endpoint_id == "antigravity"
        if antigravity and op != "kimiwork_stage":
            fields.add("host_workspace_count")
            if type(req.get("host_workspace_count")) is not int or req["host_workspace_count"] != 0:
                return {"ok": False, "code": "receipt_scope_unverified"}
        if antigravity and op in ("kimiwork_stage", "kimiwork_post"):
            fields.add("native_link")
        elif op == "kimiwork_post":
            fields.add("tool_output")
        if set(req) != fields or not isinstance(req["tool_args"], dict):
            return {"ok": False, "code": "kimiwork_bad_request"}
        try:
            production = getattr(self.service, "_production_mode", False) is True
            desktop_session = self.service._current_desktop_session() if production else self.desktop_session
            require_medium_dsh(caller, self.desktop_sid, desktop_session, no_ui_access=True)
            with self.service.store.lock(), self.service.op_lock:
                if production:
                    require_medium_dsh(caller, self.desktop_sid, self.service._current_desktop_session(), no_ui_access=True)
                if op == 'kimiwork_verify_binding':
                    session, call_id = req['session_id'], req['host_call_id']
                    from . import shared_rebind, shared_task_start

                    binding = self.service.binding(self.endpoint_id) or {}
                    if set(req['tool_args']) == {'teamup_rebind_challenge'}:
                        deployment, _ = self.service._load_deployment()
                        if (not production or not self.shared_ledger or req['tool_name'] != VERIFY_TOOL
                                or not deployment or not shared_task_start.enabled(self.service, deployment)
                                or not isinstance(call_id, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,160}', call_id)):
                            raise IntentError('receipt_scope_unverified')
                        server, _, _, _ = self.service._load_coordinator_mcp_tool(
                            'list_mcp_tasks', {'op': 'list_mcp_tasks', 'endpoint_id': self.endpoint_id, 'tool_args': {}},
                            caller, kimiwork_internal=True)
                        if self.endpoint_id == 'kimicode':
                            cwd = req['host_cwd']
                            if (not isinstance(cwd, str) or not Path(cwd).is_absolute()
                                    or Path(cwd).resolve(strict=True) != Path(server.endpoint['workspace']).resolve(strict=True)):
                                raise IntentError('receipt_scope_unverified')
                        if self.endpoint_id == 'antigravity' and (
                            not isinstance(session, str) or not re.fullmatch(r'[a-f0-9-]{36}', session)
                        ):
                            raise IntentError('receipt_scope_unverified')
                        payload = shared_rebind.capture(self.service, deployment, self.endpoint_id, session,
                                                        req['tool_args']['teamup_rebind_challenge'], desktop_session)
                        return {'ok': True, 'hook': veto(payload)}
                    challenge = req['tool_args'].get('teamup_binding_challenge')
                    session_sha = self.session_sha(binding)
                    if (not self.shared_ledger or req['tool_name'] != VERIFY_TOOL
                            or set(req['tool_args']) != {'teamup_binding_challenge'}
                            or not isinstance(challenge, str) or not re.fullmatch(r'[a-f0-9]{64}', challenge)
                            or not isinstance(session, str) or not 0 < len(session) <= 256
                            or not session_sha or not hmac.compare_digest(
                                hashlib.sha256(session.encode('utf-8')).hexdigest(), session_sha)
                            or not isinstance(call_id, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,160}', call_id)):
                        raise IntentError('receipt_scope_unverified')
                    server, _, _, _ = self.service._load_coordinator_mcp_tool(
                        'list_mcp_tasks', {'op': 'list_mcp_tasks', 'endpoint_id': self.endpoint_id, 'tool_args': {}},
                        caller, kimiwork_internal=True)
                    if self.endpoint_id == 'kimicode':
                        cwd = req['host_cwd']
                        if (not isinstance(cwd, str) or not Path(cwd).is_absolute()
                                or Path(cwd).resolve(strict=True) != Path(server.endpoint['workspace']).resolve(strict=True)):
                            raise IntentError('receipt_scope_unverified')
                    deployment, _ = self.service._load_deployment()
                    binding = self.service.binding(self.endpoint_id) or {}
                    challenge_sha = hashlib.sha256(challenge.encode('ascii')).hexdigest()
                    with self.service.store.connect() as db:
                        row = db.execute('SELECT deployment_id,ledger_id,generation,challenge_sha,expires_at,'
                                         'call_id,signed_json,used FROM shared_binding_challenges WHERE role=?',
                                         (self.endpoint_id,)).fetchone()
                    if (not row or not deployment or row[0] != deployment['deployment_id']
                            or row[1] != deployment['ledger_instance_id'] or row[2] != str(binding.get('generation') or '')
                            or not hmac.compare_digest(row[3], challenge_sha) or row[4] <= time.time()):
                        raise IntentError('binding_challenge_invalid')
                    if row[7]:
                        if row[5] != call_id or str(binding.get('verified') or '') != '1':
                            raise IntentError('binding_challenge_invalid')
                        self.service._mcp_binding(server.endpoint)
                        self.service._verify_shared_live_binding(self.endpoint_id, server.endpoint,
                                                                method='protected-original-session-hook', readback=True)
                        saved = json.loads(row[6])
                        if (not isinstance(saved, dict) or not isinstance(saved.get('receipt'), dict)
                                or any(saved['receipt'].get(k) != v for k, v in {
                                    'status': 'binding_verified', 'endpoint': self.endpoint_id,
                                    'deployment_id': row[0], 'ledger_id': row[1], 'binding_generation': row[2],
                                    'challenge_sha256': challenge_sha, 'expires_at': row[4],
                                    'session_digest': session_sha, 'tool_call_id': call_id,
                                }.items())
                                or not verify_receipt(self.config['public_key_hex'], receipt_bytes(saved['receipt']), saved.get('signature'))):
                            raise IntentError('binding_challenge_invalid')
                        return {'ok': True, 'hook': veto(saved)}
                    if str(binding.get('verified') or '') not in (('0', '1') if production else ('0',)):
                        raise IntentError('binding_challenge_invalid')
                    payload = {'status': 'binding_verified', 'endpoint': self.endpoint_id,
                               'deployment_id': row[0], 'ledger_id': row[1], 'binding_generation': row[2],
                               'challenge_sha256': challenge_sha, 'expires_at': row[4], 'issued_at': time.time(),
                               'session_digest': session_sha, 'tool_call_id': call_id,
                               'hostCompletion': 'not_verified'}
                    signed = {'receipt': payload, 'signature': self._sign(receipt_bytes(payload))}
                    if not verify_receipt(self.config['public_key_hex'], receipt_bytes(payload), signed['signature']):
                        raise IntentError('binding_challenge_invalid')
                    def consume(conn):
                        cur = conn.execute('UPDATE shared_binding_challenges SET call_id=?,signed_json=?,used=1 '
                                           'WHERE role=? AND deployment_id=? AND ledger_id=? AND generation=? '
                                           'AND challenge_sha=? AND expires_at>? AND used=0',
                                           (call_id, json.dumps(signed, sort_keys=True), self.endpoint_id,
                                            row[0], row[1], row[2], challenge_sha, time.time()))
                        if cur.rowcount != 1:
                            raise IntentError('binding_challenge_invalid')
                    with self.service._with_proof_consumer(consume):
                        self.service._verify_shared_live_binding(self.endpoint_id, server.endpoint,
                                                                method='protected-original-session-hook')
                    return {'ok': True, 'hook': veto(signed)}
                server = self.server(caller)
                binding = self._binding(server)
                tool, args = req["tool_name"], req["tool_args"]
                if op != "kimiwork_stage":
                    session, call_id = req["session_id"], req["host_call_id"]
                    if (not isinstance(session, str) or not 0 < len(session) <= 256
                            or not hmac.compare_digest(hashlib.sha256(session.encode()).hexdigest(),
                                                       binding.session_digest)
                            or not isinstance(call_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", call_id)):
                        raise IntentError("receipt_scope_unverified")
                    if self.endpoint_id == "kimicode":
                        cwd = req["host_cwd"]
                        if (not isinstance(cwd, str) or not 0 < len(cwd) <= 4096 or not Path(cwd).is_absolute()
                                or Path(cwd).resolve(strict=True) != Path(server.endpoint["workspace"]).resolve(strict=True)):
                            raise IntentError("receipt_scope_unverified")
                allowed = WRITE_TOOLS | MESSAGE_TOOLS if self.shared_ledger else WRITE_TOOLS
                expected = ({RECEIPT_TOOL} if op == "kimiwork_receipt" else
                            {INBOX_TOOL} if op == "kimiwork_inbox" and self.shared_ledger else allowed)
                if not isinstance(tool, str) or tool not in expected:
                    raise IntentError("tool_unknown")
                self.ledger.register_binding(binding, allow_current=True)
                if op == "kimiwork_receipt":
                    return {"ok": True, "hook": veto(self._receipt(server, binding, args))}
                server._check_schema(tool, args)
                if op == "kimiwork_inbox":
                    if not args.get("taskId") or args.get("includeArchived"):
                        raise IntentError("receipt_scope_unverified")
                    attempt = self._attempt(server, tool, args)
                    self._register_initial_connection(server)
                    ticket = self.queue.request(server, tool=tool, args=args, call_id=call_id,
                                                **self.credentials())
                    if ticket.get("state") != "issued":
                        raise IntentError("receipt_scope_unverified")
                    result = server.call(tool, args, proof_nonce=ticket["proofNonce"],
                                         approval_request_id=ticket["requestId"], **self.credentials())
                    data = result.get("structuredContent")
                    if result.get("isError") or not isinstance(data, dict) or not isinstance(data.get("messages"), list):
                        raise IntentError("receipt_scope_unverified")
                    payload = {"tool_name": tool, "task_id": args["taskId"], "attempt_id": attempt,
                               "endpoint": self.endpoint_id, "binding_epoch": binding.epoch,
                               "session_digest": binding.session_digest, "tool_call_id": call_id,
                               "messages": data["messages"]}
                    signed = {"receipt": payload, "signature": self._sign(receipt_bytes(payload))}
                    if len(receipt_bytes(signed)) > 28000:
                        raise IntentError("receipt_scope_unverified")
                    return {"ok": True, "hook": veto(signed)}
                link_sha = None
                if "native_link" in fields:
                    link = req["native_link"]
                    if not isinstance(link, str) or not re.fullmatch(r"[a-f0-9]{64}", link):
                        raise IntentError("native_link_invalid")
                    link_sha = hashlib.sha256(link.encode("ascii")).hexdigest()
                if op == "kimiwork_stage":
                    self._attempt(server, tool, args)
                    return {"ok": True, "intent": self.ledger.receive(self.endpoint_id, tool, args, link_sha=link_sha)}
                if op == "kimiwork_pre":
                    self._attempt(server, tool, args)
                    if antigravity:
                        link = secrets.token_hex(32)
                        self.ledger.record_pre(binding, call_id, tool, args,
                                               link_sha=hashlib.sha256(link.encode("ascii")).hexdigest())
                        return {"ok": True, "native_link": link}
                    self.ledger.record_pre(binding, call_id, tool, args)
                elif op == "kimiwork_post":
                    ticket = self.ledger.record_post(binding, call_id, tool, args, req.get("tool_output"), link_sha=link_sha)
                    self._register_initial_connection(server)
                    card = self.queue.request(
                        server, tool=tool, args=args, call_id=call_id,
                        hook_evidence=ticket["hook_evidence"], **self.credentials(),
                    )
                    if tool in WRITE_TOOLS and card.get("state") == "approved":
                        current = self.queue.intents[card["requestId"]]
                        if not current.policy_preauthorized:
                            raise IntentError("approval_link_unavailable")
                        return self._execute_approved(current, ticket["intent_id"], binding)
                    if tool in MESSAGE_TOOLS:
                        if card.get("state") == "committed":
                            return {"ok": True}
                        if card.get("state") == "pending":
                            self.cards[card["requestId"]] = (ticket, binding)
                            return {"ok": True}
                        if card.get("state") != "approved":
                            raise IntentError("approval_link_unavailable")
                        current = self.queue.intents[card["requestId"]]
                        try:
                            self.ledger.link_coordinator_approval(binding, ticket["intent_id"], server,
                                                                   self.queue, current.request_id)
                            self.queue.issue(current)
                            result = server.call(tool, args, connection_id=current.connection_id,
                                                 connection_proof=current.connection_proof,
                                                 proof_nonce=current.nonce, approval_request_id=current.request_id)
                            committed = self.queue.stored_proof(server, current.request_id, current.connection_id,
                                                                 current.card["bindingGeneration"])
                            if result.get("isError") or not committed or not committed[5]:
                                current.state = "needs_verification"
                                raise IntentError("message_commit_unverified")
                            current.state = "committed"
                        except (DomainError, EndpointError, IntentError, OSError, sqlite3.Error, ValueError):
                            current.state = "needs_verification"
                            raise
                        return {"ok": True}
                    self.cards = {request: info for request, info in self.cards.items() if request in self.queue.intents}
                    self.cards[card["requestId"]] = (ticket, binding)
                elif op == "kimiwork_failure":
                    self.ledger.record_failure(binding, call_id)
                    for request in self.cards:
                        card = self.queue.intents.get(request)
                        if card and card.call_id == call_id and card.state == "pending":
                            card.state = "cancelled"
                return {"ok": True}
        except (DomainError, EndpointError, IntentError) as exc:
            return {"ok": False, "code": exc.code}
        except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
            return {"ok": False, "code": "kimiwork_coordinator_unavailable"}

    def decide(self, req, intent):
        request_id = intent.request_id
        digest = req["displayed_digest"]
        decision = req["decision"]
        current = self.server(intent.server._caller_token)
        response = self.queue.decide(request_id, digest, decision, server=current)
        pair = self.cards.get(request_id)
        if pair is None:
            return response
        ticket, binding = pair
        intent_id = ticket["intent_id"]
        if decision == "reject" and response["state"] == "rejected":
            self.ledger.decide(intent_id, ticket["nonce"], ticket["displayed_digest"], approve=False)
            self.cards.pop(request_id, None)
            return response
        if decision != "approve" or response["state"] != "approved":
            return response
        try:
            return self._execute_approved(intent, intent_id, binding)
        finally:
            # A repeat click must never resume an interrupted dispatch.
            self.cards.pop(request_id, None)

    def _execute_approved(self, intent, intent_id, binding):
        request_id = intent.request_id
        try:
            self.ledger.link_coordinator_approval(binding, intent_id, intent.server, self.queue, request_id)
            self.queue.issue(intent)
            # The proof stays within this process. A replayed decision or receipt query cannot dispatch.
            result = intent.server.call(intent.tool, intent.args, connection_id=intent.connection_id,
                                        connection_proof=intent.connection_proof, proof_nonce=intent.nonce,
                                        approval_request_id=request_id)
            committed = self.queue.stored_proof(intent.server, request_id, intent.connection_id,
                                               intent.card["bindingGeneration"])
            if result.get("isError") is True or not committed or not committed[5]:
                intent.state = "needs_verification"
                return {**intent.response(), "code": (result.get("_meta") or {}).get("errorCode", "receipt_unverified")}
            intent.state = "committed"
            return {"ok": True, "requestId": request_id, "state": "committed"}
        except (DomainError, EndpointError, IntentError, OSError, sqlite3.Error, ValueError) as error:
            intent.state = "needs_verification"
            return {**intent.response(), "code": getattr(error, "code", "receipt_unverified")}

    def _receipt(self, server, binding, args):
        intent_id = args.get("intent_id")
        if (set(args) - {"intent_id", "wait_ms"} or not isinstance(intent_id, str)
                or not re.fullmatch(r"[0-9a-f]{64}", intent_id)
                or type(args.get("wait_ms", 0)) is not int or args.get("wait_ms", 0) != 0):
            raise IntentError("receipt_scope_unverified")
        scope = self.ledger.paired_request(binding, intent_id)
        if scope is None:
            return {"status": "pending_verification"}
        task, attempt, request = scope
        branch = self.service._mcp_branch(task, server.endpoint)
        if int(branch["current_attempt"] or 0) != attempt:
            raise IntentError("receipt_scope_unverified")
        if request is None:
            result = self.ledger.read_result(binding, intent_id, scope=(task, attempt))
            if result.get("status") in ("awaiting_human_approval", "awaiting_coordinator_link"):
                active = any(ticket.get("intent_id") == intent_id and request_id in self.queue.intents
                             and self.queue.intents[request_id].state == "pending"
                             for request_id, (ticket, _) in self.cards.items())
                if not active:
                    return {"status": "needs_verification", "reason_code": "approval_state_lost"}
            return result
        result = self.ledger.reconcile_coordinator_receipt(binding, intent_id, server,
                                                          connection_proof=self.credentials()["connection_proof"])
        receipt = result.get("receipt") or {}
        claim = receipt.get("claim_receipt")
        if claim:
            try:
                workspace = self.service._read_manual_worktree(
                    endpoint=server.endpoint, task_id=task, attempt_no=attempt,
                    receipt_id=claim, generation=str(binding.epoch),
                )
            except DomainError:
                return result
            return {**result, "workspace": workspace}
        return result
