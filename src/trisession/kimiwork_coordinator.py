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

from .admin_auth import get_current_windows_token_identity, verify_medium_dsh_layout, verify_protected_path
from .approval import ApprovalQueue, register_connection, require_medium_dsh
from .core import DomainError
from .intent_signing import EnrolledReceiptSigner
from .kimiwork_bridge import RECEIPT_TOOL, veto
from .kimiwork_intents import Binding, IntentError, IntentLedger, WRITE_TOOLS
from .mcp_server import EndpointError


class KimiWorkCoordinator:
    """Only the isolated, protected Windows deployment may enable this runtime."""

    def __init__(self, service, deployment):
        self.service = service
        hosts = [host for host in ("kimiwork", "kimicode", "antigravity") if deployment.get(host + "_manual") is not None]
        if len(hosts) != 1:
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
                and all(deployment.get(host + "_manual") is None for host in ("kimiwork", "kimicode", "antigravity")
                        if host != self.endpoint_id))

    def server(self, caller, *, setup=False):
        if setup and caller is None:
            caller = get_current_windows_token_identity()
        server, _, _, _ = self.service._load_coordinator_mcp_tool(
            "list_mcp_tasks", {"op": "list_mcp_tasks", "endpoint_id": self.endpoint_id, "tool_args": {}},
            caller, approval_setup=setup, kimiwork_internal=True,
        )
        if server.endpoint.get("hostType") != self.endpoint_id:
            raise IntentError("binding_unverified")
        if self.endpoint_id in ("kimicode", "antigravity"):
            binding = self.service._mcp_binding(server.endpoint)
            if (binding.get("harness") != self.endpoint_id or binding.get("host") != ("antigravity-desktop" if self.endpoint_id == "antigravity" else "kimi-code-desktop")
                    or binding.get("host_version") != self.config["host_version"]
                    or hashlib.sha256(binding["session_id"].encode("utf-8")).hexdigest() != self.config["session_sha256"]):
                raise IntentError("binding_unverified")
        return server

    def matches_attempt(self, server, binding, live, tool):
        if (live is None or server.endpoint["endpointId"] != self.endpoint_id
                or binding.get("harness") != self.endpoint_id or not self.service._same_attempt_target(live, binding)
                or int(live["attempt_no"]) != 1
                or json.loads(live["worktree_json"] or "{}").get("dispatch_mode") != "manual_wake"):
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

    def _register_initial_connection(self, server):
        # A configured connection is enrolled once. Expiry and revocation stay effective.
        connection_id = self.config["connection_id"]
        with closing(sqlite3.connect(server.proof_db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE name='trusted_connections'").fetchone()
            exists = table and db.execute(
                "SELECT 1 FROM trusted_connections WHERE connection_id=?", (connection_id,),
            ).fetchone()
        if not exists:
            register_connection(server, connection_id=connection_id, credential_sha=hashlib.sha256(
                self.config["connection_proof"].encode("ascii")).hexdigest())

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
            require_medium_dsh(caller, self.desktop_sid, self.desktop_session, no_ui_access=True)
            with self.service.store.lock(), self.service.op_lock:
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
                if not isinstance(tool, str) or tool not in (WRITE_TOOLS if op != "kimiwork_receipt" else {RECEIPT_TOOL}):
                    raise IntentError("tool_unknown")
                self.ledger.register_binding(binding, allow_current=True)
                if op == "kimiwork_receipt":
                    return {"ok": True, "hook": veto(self._receipt(server, binding, args))}
                server._check_schema(tool, args)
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
                        connection_id=self.config["connection_id"], connection_proof=self.config["connection_proof"],
                        hook_evidence=ticket["hook_evidence"],
                    )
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
        finally:
            # A repeat click must never resume an interrupted dispatch.
            self.cards.pop(request_id, None)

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
            return self.ledger.read_result(binding, intent_id, scope=(task, attempt))
        result = self.ledger.reconcile_coordinator_receipt(binding, intent_id, server,
                                                          connection_proof=self.config["connection_proof"])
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
