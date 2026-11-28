
"""Isolated Kimi Work async intent contract.

The caller of hook(), approval and scoped receipt APIs is a trusted adapter.
This module is not wired to MCP, a named pipe, or the production state store.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import hmac
import json
import math
from pathlib import Path
import re
import secrets
import sqlite3
import time

from .mcp_server import EndpointError, ToolServer
from .approval import MESSAGE_TOOLS


WRITE_TOOLS = frozenset({"trisession_claim_task", "trisession_submit_result"})
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_CALL = re.compile(r"[\w.:/-]{1,192}\Z")
_RESULTS = frozenset({"worktree_root", "branch", "commit_sha", "artifact_digest",
                      "claim_receipt", "handback_receipt", "approval_request_id", "content_sha256", "message_id"})
_TERMINAL = frozenset({"executed", "denied", "expired", "rejected"})


class IntentError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def receipt_bytes(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _arguments(tool: str, args: dict) -> tuple[str, str]:
    if tool not in WRITE_TOOLS | MESSAGE_TOOLS:
        raise IntentError("tool_out_of_scope")
    try:
        ToolServer._check_schema(None, tool, args)
        packed = receipt_bytes(args)
    except (EndpointError, TypeError, ValueError, RecursionError) as error:
        raise IntentError("invalid_arguments") from error
    if len(packed) > 65536 or not args.get("taskId"):
        raise IntentError("invalid_arguments")
    return packed.decode("utf-8"), sha256(packed).hexdigest()


@dataclass(frozen=True)
class Binding:
    """Already validated by a separate trusted caller transport."""
    endpoint: str
    epoch: int
    session_digest: str


class IntentLedger:
    def __init__(self, path: Path, *, sign, resolve_attempt, execute, clock=time.time,
                 allow_hook_registration: bool = False):
        self.path = Path(path)
        self.sign = sign
        self.resolve_attempt = resolve_attempt
        self.execute = execute
        self.clock = clock
        if type(allow_hook_registration) is not bool:
            raise TypeError("allow_hook_registration must be a boolean")
        self.allow_hook_registration = allow_hook_registration
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS kwi_sequence (id INTEGER PRIMARY KEY, value INTEGER NOT NULL);
                INSERT OR IGNORE INTO kwi_sequence VALUES (1, 0);
                CREATE TABLE IF NOT EXISTS kwi_binding (
                    endpoint TEXT PRIMARY KEY, epoch INTEGER NOT NULL, session TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS kwi_pre (
                    endpoint TEXT NOT NULL, call_id TEXT NOT NULL, epoch INTEGER NOT NULL,
                    tool TEXT NOT NULL, args_sha TEXT NOT NULL, seq INTEGER NOT NULL,
                    expires REAL NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY(endpoint, call_id)
                );
                CREATE TABLE IF NOT EXISTS kwi_intent (
                    id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, epoch INTEGER NOT NULL,
                    tool TEXT NOT NULL, args TEXT NOT NULL, args_sha TEXT NOT NULL,
                    seq INTEGER NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL,
                    call_id TEXT, session TEXT, attempt INTEGER, nonce TEXT UNIQUE,
                    displayed_digest TEXT, terminal TEXT
                );
                CREATE INDEX IF NOT EXISTS kwi_intent_liveness ON kwi_intent (state, expires);
                CREATE TABLE IF NOT EXISTS kwi_coordinator_approval (
                    intent_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
                    connection_id TEXT NOT NULL, registration_sha TEXT NOT NULL
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            for table in ("kwi_pre", "kwi_intent"):
                columns = db.execute(f"PRAGMA table_info({table})").fetchall()
                if not any(column[1] == "hook_evidence" for column in columns):
                    db.execute(f"ALTER TABLE {table} ADD COLUMN hook_evidence TEXT")
            columns = {row[1] for row in db.execute("PRAGMA table_info(kwi_pre)")}
            for column in ("link_sha", "linked_intent"):
                if column not in columns:
                    db.execute(f"ALTER TABLE kwi_pre ADD COLUMN {column} TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS kwi_pre_link_sha ON kwi_pre(link_sha)")
            db.commit()

    @contextmanager
    def _tx(self):
        with closing(sqlite3.connect(self.path, timeout=5, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    @staticmethod
    def _sequence(db) -> int:
        db.execute("UPDATE kwi_sequence SET value=value+1 WHERE id=1")
        return db.execute("SELECT value FROM kwi_sequence WHERE id=1").fetchone()[0]

    @staticmethod
    def _binding(db, binding: Binding) -> None:
        if type(binding.epoch) is not int or binding.epoch < 1:
            raise IntentError("binding_unverified")
        row = db.execute("SELECT epoch, session FROM kwi_binding WHERE endpoint=?",
                         (binding.endpoint,)).fetchone()
        if not row or tuple(row) != (binding.epoch, binding.session_digest):
            raise IntentError("binding_unverified")

    @staticmethod
    def _call_id(call_id: str) -> None:
        if not isinstance(call_id, str) or not _CALL.fullmatch(call_id):
            raise IntentError("native_call_invalid")

    @staticmethod
    def _intent(db, ident: str):
        if not isinstance(ident, str) or not _HEX.fullmatch(ident):
            raise IntentError("intent_unknown")
        row = db.execute("SELECT * FROM kwi_intent WHERE id=?", (ident,)).fetchone()
        if not row:
            raise IntentError("intent_unknown")
        return row

    def _finish(self, db, row, decision: str, code: str, result: dict | None = None):
        if decision not in _TERMINAL:
            raise IntentError("decision_invalid")
        if result is not None and (not isinstance(result, dict) or set(result) - _RESULTS
                                  or any(not isinstance(v, str) for v in result.values())):
            raise IntentError("unsafe_result")
        args = json.loads(row["args"])
        receipt = {
            "receipt_version": 1, "intent_id": row["id"], "tool_call_id": row["call_id"],
            "endpoint": row["endpoint"], "binding_epoch": row["epoch"], "session_digest": row["session"],
            "tool_name": row["tool"], "args_sha256": row["args_sha"], "decision": decision,
            "reason_code": code, "task_id": args["taskId"], "attempt_id": row["attempt"],
            "ledger_seq": self._sequence(db),
        }
        if row["hook_evidence"] == "registered":
            receipt["hook_evidence"] = "registered"
        receipt.update(result or {})
        signature = self.sign(receipt_bytes(receipt))
        if not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{128}", signature):
            raise IntentError("receipt_signature_invalid")
        signed = {"receipt": receipt, "signature": signature}
        db.execute("UPDATE kwi_intent SET state=?, terminal=?, nonce=NULL, args=? WHERE id=?",
                   (decision, receipt_bytes(signed).decode(), receipt_bytes({"taskId": args["taskId"]}).decode(), row["id"]))
        return signed

    def register_binding(self, binding: Binding, *, allow_current: bool = False) -> None:
        if (not isinstance(binding.endpoint, str) or not re.fullmatch(r"[\w-]{1,48}", binding.endpoint)
                or type(binding.epoch) is not int or binding.epoch < 1
                or not isinstance(binding.session_digest, str) or not _HEX.fullmatch(binding.session_digest)):
            raise IntentError("binding_invalid")
        with self._tx() as db:
            old = db.execute("SELECT epoch, session FROM kwi_binding WHERE endpoint=?", (binding.endpoint,)).fetchone()
            if old and allow_current and (old[0], old[1]) == (binding.epoch, binding.session_digest):
                return
            if old and binding.epoch <= old[0]:
                raise IntentError("binding_epoch_stale")
            db.execute("INSERT OR REPLACE INTO kwi_binding VALUES (?, ?, ?)",
                       (binding.endpoint, binding.epoch, binding.session_digest))
            db.execute("UPDATE kwi_pre SET state='revoked' WHERE endpoint=? AND state='pre_registered'",
                       (binding.endpoint,))
            rows = db.execute("SELECT * FROM kwi_intent WHERE endpoint=? AND state IN "
                              "('received_unverified','awaiting_human_approval','awaiting_coordinator_link')", (binding.endpoint,)).fetchall()
            for row in rows:
                self._finish(db, row, "rejected", "stale_binding_epoch")

    @staticmethod
    def _completed_hook(now: float, completed_at: float, deadline: float) -> bool:
        return (type(completed_at) in (int, float) and type(deadline) in (int, float)
                and math.isfinite(completed_at) and math.isfinite(deadline)
                and now - 60 <= completed_at <= now < deadline <= completed_at + 60)

    def _hook_evidence(self, now, completed_at, deadline, stage: str) -> str:
        if completed_at is None and deadline is None and self.allow_hook_registration:
            return "registered"
        if not self._completed_hook(now, completed_at, deadline):
            raise IntentError(f"{stage}_completion_unverified")
        return "host_completed"

    def record_pre(self, binding: Binding, call_id: str, tool: str, args: dict, *,
                   completed_at: float | None = None, deadline: float | None = None,
                   link_sha: str | None = None):
        """Register the trusted hook payload, or require host completion in strict mode."""
        self._call_id(call_id)
        _, args_sha = _arguments(tool, args)
        if link_sha is not None and (binding.endpoint != "antigravity" or not _HEX.fullmatch(link_sha)):
            raise IntentError("native_link_invalid")
        with self._tx() as db:
            self._binding(db, binding)
            now = self.clock()
            evidence = self._hook_evidence(now, completed_at, deadline, "pre")
            seq = self._sequence(db)
            try:
                db.execute("INSERT INTO kwi_pre "
                           "(endpoint,call_id,epoch,tool,args_sha,seq,expires,state,hook_evidence,link_sha) VALUES (?,?,?,?,?,?,?,'pre_registered',?,?)",
                           (binding.endpoint, call_id, binding.epoch, tool, args_sha, seq, now + 60, evidence, link_sha))
            except sqlite3.IntegrityError as error:
                raise IntentError("native_call_replayed") from error

    def receive(self, endpoint: str, tool: str, args: dict, *, link_sha: str | None = None) -> dict:
        """Handle a shared MCP request without looking up or consuming a pre-proof."""
        packed, args_sha = _arguments(tool, args)
        with self._tx() as db:
            binding = db.execute("SELECT epoch FROM kwi_binding WHERE endpoint=?", (endpoint,)).fetchone()
            if not binding:
                raise IntentError("endpoint_unregistered")
            now = self.clock()
            pre = None
            if endpoint == "antigravity":
                pre = db.execute("SELECT * FROM kwi_pre WHERE endpoint=? AND link_sha=?",
                                 (endpoint, link_sha)).fetchone() if link_sha else None
                if (pre is None or pre["linked_intent"] is not None or pre["expires"] <= now
                        or tuple(pre[k] for k in ("epoch", "tool", "args_sha", "state")) !=
                        (binding[0], tool, args_sha, "pre_registered")):
                    raise IntentError("native_link_unverified")
            elif link_sha is not None:
                raise IntentError("native_link_invalid")
            # Retain the ID tombstone, discard raw arguments of abandoned MCP responses.
            db.execute("UPDATE kwi_intent SET state='expired', args='{}' WHERE endpoint=? "
                       "AND state='received_unverified' AND expires<=?", (endpoint, now))
            # No approval UI, business writer or pre-proof is consulted on this path.
            live = db.execute("SELECT count(*) FROM kwi_intent WHERE endpoint=? AND state IN "
                              "('received_unverified','awaiting_human_approval','awaiting_coordinator_link') AND expires>?",
                              (endpoint, now)).fetchone()[0]
            if live >= 64:
                raise IntentError("pending_intent_limit")
            ident = secrets.token_hex(32)
            seq = self._sequence(db)
            db.execute("INSERT INTO kwi_intent (id,endpoint,epoch,tool,args,args_sha,seq,expires,state) "
                       "VALUES (?,?,?,?,?,?,?,?,'received_unverified')",
                       (ident, endpoint, binding[0], tool, packed, args_sha, seq, now + 10))
            if pre is not None:
                db.execute("UPDATE kwi_pre SET linked_intent=? WHERE endpoint=? AND call_id=?",
                           (ident, endpoint, pre["call_id"]))
        return {"intent_id": ident, "status": "intent_received_pending_verification",
                "tool": tool, "args_sha256": args_sha,
                "next_action": "Call trisession_get_intent_result with this intent_id."}

    def record_post(self, binding: Binding, call_id: str, tool: str, args: dict,
                    tool_output: str | None, *, completed_at: float | None = None,
                    deadline: float | None = None, link_sha: str | None = None) -> dict:
        """Return an internal ticket for the approval UI. The hook receives only an ACK."""
        self._call_id(call_id)
        _, args_sha = _arguments(tool, args)
        if binding.endpoint == "antigravity":
            if tool_output is not None or not isinstance(link_sha, str) or not _HEX.fullmatch(link_sha):
                raise IntentError("native_link_invalid")
        elif link_sha is not None:
            raise IntentError("native_link_invalid")
        else:
            try:
                if not isinstance(tool_output, str) or len(tool_output.encode("utf-8")) >= 512:
                    raise ValueError("invalid response length")
                bridge_result = json.loads(tool_output, object_pairs_hook=_unique_json)
                if not isinstance(bridge_result, dict):
                    raise ValueError("invalid response structure")
            except (UnicodeError, ValueError) as error:
                raise IntentError("intent_response_invalid") from error
            expected = {"intent_id": bridge_result.get("intent_id"),
                        "status": "intent_received_pending_verification", "tool": tool, "args_sha256": args_sha,
                        "next_action": "Call trisession_get_intent_result with this intent_id."}
            if bridge_result != expected:
                raise IntentError("intent_response_mismatch")
        missing = False
        with self._tx() as db:
            self._binding(db, binding)
            if binding.endpoint == "antigravity":
                link = db.execute("SELECT linked_intent FROM kwi_pre WHERE endpoint=? AND call_id=? "
                                  "AND link_sha=? AND epoch=? AND tool=? AND args_sha=?",
                                  (binding.endpoint, call_id, link_sha, binding.epoch, tool, args_sha)).fetchone()
                if not link or not link[0]:
                    raise IntentError("native_link_unverified")
                ident = link[0]
            else:
                ident = expected["intent_id"]
            row = self._intent(db, ident)
            now = self.clock()
            evidence = self._hook_evidence(now, completed_at, deadline, "post")
            if (row["endpoint"], row["epoch"], row["tool"], row["args_sha"]) != (
                    binding.endpoint, binding.epoch, tool, args_sha):
                raise IntentError("intent_scope_mismatch")
            if row["state"] != "received_unverified" or row["expires"] <= now:
                raise IntentError("intent_unavailable")
            pre = db.execute("SELECT * FROM kwi_pre WHERE endpoint=? AND call_id=?",
                             (binding.endpoint, call_id)).fetchone()
            if not pre:
                missing = True
                db.execute("INSERT INTO kwi_pre "
                           "(endpoint,call_id,epoch,tool,args_sha,seq,expires,state,hook_evidence) VALUES (?,?,?,?,?,?,?,'missing_pre',NULL)", (
                    binding.endpoint, call_id, binding.epoch, tool, args_sha, self._sequence(db), now))
                db.execute("UPDATE kwi_intent SET state='rejected', args='{}' WHERE id=?", (row["id"],))
            elif (pre["epoch"], pre["tool"], pre["args_sha"], pre["state"]) != (
                    binding.epoch, tool, args_sha, "pre_registered"):
                raise IntentError("pre_scope_mismatch")
            elif (pre["hook_evidence"] or "host_completed") != evidence:
                raise IntentError("hook_evidence_mismatch")
            elif pre["expires"] <= now or pre["seq"] >= row["seq"]:
                raise IntentError("pre_causality_unverified")
            else:
                frozen_args = json.loads(row["args"])
                attempt = self.resolve_attempt(db, tool, frozen_args)
                if type(attempt) is not int or attempt < 1:
                    raise IntentError("attempt_unverified")
                ticket = {"intent_id": row["id"], "binding_epoch": binding.epoch,
                          "session_digest": binding.session_digest, "tool_call_id": call_id,
                          "tool": tool, "args_sha256": args_sha, "task_id": frozen_args["taskId"], "attempt": attempt}
                if evidence == "registered":
                    ticket["hook_evidence"] = evidence
                shown = sha256(receipt_bytes(ticket)).hexdigest()
                nonce = secrets.token_hex(32)
                db.execute("UPDATE kwi_pre SET state='paired' WHERE endpoint=? AND call_id=?",
                           (binding.endpoint, call_id))
                next_state = ("awaiting_coordinator_link" if tool in MESSAGE_TOOLS and evidence != "registered"
                              else "awaiting_human_approval")
                db.execute("UPDATE kwi_intent SET state=?, call_id=?, session=?, "
                           "attempt=?, nonce=?, displayed_digest=?, expires=?, hook_evidence=? WHERE id=?",
                           (next_state, call_id, binding.session_digest, attempt, nonce, shown, now + 150, evidence, row["id"]))
        if missing:
            raise IntentError("missing_pre_proof")
        return {"intent_id": row["id"], "nonce": nonce, "displayed_digest": shown,
                "hook_evidence": evidence}

    def record_failure(self, binding: Binding, call_id: str) -> None:
        self._call_id(call_id)
        with self._tx() as db:
            self._binding(db, binding)
            db.execute("INSERT OR IGNORE INTO kwi_pre "
                           "(endpoint,call_id,epoch,tool,args_sha,seq,expires,state,hook_evidence) VALUES (?,?,?,'','',?,?,'aborted_tool_error',NULL)",
                       (binding.endpoint, call_id, binding.epoch, self._sequence(db), self.clock()))
            db.execute("UPDATE kwi_pre SET state='aborted_tool_error' WHERE endpoint=? AND call_id=? "
                       "AND epoch=? AND state='pre_registered'", (binding.endpoint, call_id, binding.epoch))
            row = db.execute("SELECT * FROM kwi_intent WHERE endpoint=? AND epoch=? AND call_id=? "
                             "AND state IN ('awaiting_human_approval','awaiting_coordinator_link')",
                             (binding.endpoint, binding.epoch, call_id)).fetchone()
            if row:
                db.execute("UPDATE kwi_pre SET state='aborted_tool_error' WHERE endpoint=? AND call_id=? AND epoch=?",
                           (binding.endpoint, call_id, binding.epoch))
                self._finish(db, row, "rejected", "host_tool_failed")

    def _verify_coordinator_scope(self, db, binding: Binding, intent_id: str, server):
        self._binding(db, binding)
        row = self._intent(db, intent_id)
        if ((row["endpoint"], row["epoch"], row["session"]) !=
                (binding.endpoint, binding.epoch, binding.session_digest)
                or server.endpoint_id != binding.endpoint
                or sha256(str(server.endpoint.get("sessionId") or "").encode()).hexdigest() != binding.session_digest):
            raise IntentError("approval_scope_mismatch")
        return row

    @contextmanager
    def _require_coordinator_issue_link(self, intent_id: str, binding: Binding, intent):
        from .approval import ApprovalQueue

        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise ValueError("approval link requires DELETE journal mode")
            try:
                row = self._verify_coordinator_scope(db, binding, intent_id, intent.server)
            except IntentError as error:
                raise ValueError("approval link scope mismatch") from error
            link = db.execute("SELECT * FROM kwi_coordinator_approval WHERE intent_id=?", (intent_id,)).fetchone()
            registration = sha256(receipt_bytes(ApprovalQueue.registration(intent.server))).hexdigest()
            if (link is None or row["state"] not in ("awaiting_coordinator_commit", "executed")
                    or (link["request_id"], link["connection_id"], link["registration_sha"]) !=
                       (intent.request_id, intent.connection_id, registration)
                    or (row["call_id"], row["tool"], row["args_sha"], row["attempt"], row["epoch"],
                        json.loads(row["args"])["taskId"]) !=
                       (intent.call_id, intent.tool, intent.card["argsSha"], intent.card["attempt"],
                        int(intent.card["bindingGeneration"]), intent.card["taskId"])):
                raise ValueError("approval link differs from persisted intent")
            # Keep this snapshot's read lock until the proof operation commits.
            yield

    def link_coordinator_approval(self, binding: Binding, intent_id: str, server, queue, request_id: str) -> None:
        """Pin the approved coordinator card before the guarded proof is issued."""
        from .approval import ApprovalQueue

        with server.service.store.lock(), server.service.op_lock, self._tx() as db:
            row = self._verify_coordinator_scope(db, binding, intent_id, server)
            if row["hook_evidence"] == "registered" and not self.allow_hook_registration:
                raise IntentError("hook_registration_disabled")
            previous = db.execute("SELECT request_id FROM kwi_coordinator_approval WHERE intent_id=?",
                                  (intent_id,)).fetchone()
            if previous and previous[0] == request_id:
                return
            required_state = ("awaiting_coordinator_link" if row["tool"] in MESSAGE_TOOLS
                              and row["hook_evidence"] != "registered" else "awaiting_human_approval")
            if (previous or row["state"] != required_state or row["expires"] <= self.clock()):
                raise IntentError("approval_link_unavailable")
            if queue is not server.service._approval_queue:
                raise IntentError("approval_card_unverified")
            queue.prune()
            intent = queue.intents.get(request_id)
            if intent is None or intent.server is not server or intent.state != "approved":
                raise IntentError("approval_card_unverified")
            queue.require_registration(server, intent)
            card = intent.card
            if ((intent.call_id, intent.tool, card.get("taskId"), card.get("attempt"),
                 card.get("bindingGeneration"), card.get("argsSha")) !=
                (row["call_id"], row["tool"], json.loads(row["args"])["taskId"], row["attempt"],
                 str(row["epoch"]), row["args_sha"])):
                raise IntentError("approval_card_unverified")
            registration = sha256(receipt_bytes(ApprovalQueue.registration(server))).hexdigest()
            try:
                db.execute("INSERT INTO kwi_coordinator_approval VALUES (?,?,?,?)",
                           (intent_id, request_id, intent.connection_id, registration))
            except sqlite3.IntegrityError as error:
                raise IntentError("approval_link_reused") from error
            # The coordinator now owns approval, expiry, and business decisions.
            db.execute("UPDATE kwi_intent SET state='awaiting_coordinator_commit', nonce=NULL WHERE id=?",
                       (intent_id,))
            intent.durable_link_guard = lambda current: self._require_coordinator_issue_link(intent_id, binding, current)

    def reconcile_coordinator_receipt(self, binding: Binding, intent_id: str, server,
                                      *, connection_proof: str) -> dict:
        """Publish once from an already committed original approval; never execute a tool."""
        from .approval import ApprovalQueue

        with server.service.store.lock(), server.service.op_lock:
            with self._tx() as db:
                row = self._verify_coordinator_scope(db, binding, intent_id, server)
                link = db.execute("SELECT * FROM kwi_coordinator_approval WHERE intent_id=?",
                                  (intent_id,)).fetchone()
                if link is None:
                    raise IntentError("approval_link_missing")
                registered = sha256(receipt_bytes(ApprovalQueue.registration(server))).hexdigest()
                if registered != link["registration_sha"]:
                    raise IntentError("approval_registration_changed")
                committed = ApprovalQueue.read_committed_business_receipt(
                    server, request_id=link["request_id"], connection_id=link["connection_id"],
                    connection_proof=connection_proof, generation=str(binding.epoch),
                    task_id=json.loads(row["args"])["taskId"], attempt=row["attempt"],
                    host_call_id=row["call_id"], tool=row["tool"], args_sha=row["args_sha"],
                )
                if committed is None:
                    queue = server.service._approval_queue
                    original = queue.intents.get(link["request_id"]) if queue else None
                    if (original is None or original.state not in ("approved", "issued")
                            or original.deadline <= time.time()):
                        return {"status": "needs_verification"}
                    return {"status": "awaiting_coordinator_commit"}
                if committed["decision"] not in ("executed", "historical"):
                    return {"status": committed["decision"]}
                if row["terminal"]:
                    return json.loads(row["terminal"])
                if row["state"] != "awaiting_coordinator_commit":
                    raise IntentError("approval_link_unavailable")
                result = {"approval_request_id": link["request_id"]}
                if row["tool"] == "trisession_claim_task":
                    if not re.fullmatch(r"CLM-[0-9a-f]{20}", committed["receipt_id"]):
                        raise IntentError("coordinator_receipt_invalid")
                    result["claim_receipt"] = committed["receipt_id"]
                elif row["tool"] in MESSAGE_TOOLS:
                    if not re.fullmatch(r"M-[0-9a-f]{32}", committed["receipt_id"]):
                        raise IntentError("coordinator_receipt_invalid")
                    result["message_id"] = committed["receipt_id"]
                else:
                    if not re.fullmatch(r"R-[0-9a-f]{16}", committed["receipt_id"]):
                        raise IntentError("coordinator_receipt_invalid")
                    for key in ("commit_sha", "content_sha256"):
                        if key not in committed:
                            raise IntentError("coordinator_receipt_invalid")
                        result[key] = committed[key]
                    result["handback_receipt"] = committed["receipt_id"]
                return self._finish(db, row, "executed", "coordinator_committed", result)

    def decide(self, intent_id: str, nonce: str, displayed_digest: str, *, approve: bool) -> dict:
        """Execute inside the trusted approver path and the same ledger transaction."""
        if type(approve) is not bool or not isinstance(nonce, str) or not isinstance(displayed_digest, str):
            raise IntentError("approval_invalid")
        with self._tx() as db:
            row = self._intent(db, intent_id)
            if (row["state"] != "awaiting_human_approval"
                    or not hmac.compare_digest(row["nonce"], nonce)
                    or not hmac.compare_digest(row["displayed_digest"], displayed_digest)):
                raise IntentError("approval_mismatch")
            self._binding(db, Binding(row["endpoint"], row["epoch"], row["session"]))
            if row["hook_evidence"] == "registered" and not self.allow_hook_registration:
                raise IntentError("hook_registration_disabled")
            if row["expires"] <= self.clock():
                return self._finish(db, row, "expired", "approval_timeout")
            if not approve:
                return self._finish(db, row, "denied", "human_denied")
            args = json.loads(row["args"])
            current_attempt = self.resolve_attempt(db, row["tool"], args)
            if type(current_attempt) is not int or current_attempt != row["attempt"]:
                return self._finish(db, row, "rejected", "attempt_changed")
            # The internal fixture writer must use this transaction without committing or doing external I/O.
            result = self.execute(db, row["tool"], args, row["attempt"])
            if not isinstance(result, dict):
                raise IntentError("execution_result_unverified")
            if row["tool"] == "trisession_claim_task":
                valid = bool(re.fullmatch(r"CLM-[0-9a-f]{20}", str(result.get("claim_receipt", ""))))
            else:
                valid = (bool(re.fullmatch(r"R-[0-9a-f]{16}", str(result.get("handback_receipt", ""))))
                         and bool(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", str(result.get("commit_sha", ""))))
                         and bool(_HEX.fullmatch(str(result.get("artifact_digest", "")))))
            if not valid:
                raise IntentError("execution_result_unverified")
            return self._finish(db, row, "executed", "approved", result)

    def expire_intents(self) -> None:
        """Advance expiry from the coordinator writer, never from receipt queries."""
        with self._tx() as db:
            now = self.clock()
            db.execute("UPDATE kwi_intent SET state='expired', args='{}' WHERE "
                       "state='received_unverified' AND expires<=?", (now,))
            rows = db.execute("SELECT * FROM kwi_intent WHERE state IN ('awaiting_human_approval','awaiting_coordinator_link') "
                              "AND expires<=?", (now,)).fetchall()
            for row in rows:
                self._finish(db, row, "expired", "approval_timeout")

    def paired_request(self, binding: Binding, intent_id: str) -> tuple[str, int, str | None] | None:
        """Resolve scope only from a paired intent in the current verified session."""
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            self._binding(db, binding)
            row = db.execute(
                "SELECT kwi_intent.*, kwi_coordinator_approval.request_id AS coordinator_request "
                "FROM kwi_intent LEFT JOIN kwi_coordinator_approval ON kwi_intent.id=kwi_coordinator_approval.intent_id "
                "WHERE id=? AND endpoint=? AND epoch=? AND session=?",
                (intent_id, binding.endpoint, binding.epoch, binding.session_digest),
            ).fetchone()
            if row is None:
                return None
            return json.loads(row["args"])["taskId"], row["attempt"], row["coordinator_request"]

    def read_result(self, binding: Binding, intent_id: str, *, wait_ms: int = 0,
                    scope: tuple[str, int] | None = None) -> dict:
        """Read a snapshot scoped to a verified session, without advancing expiry."""
        if type(wait_ms) is not int or not 0 <= wait_ms <= 25000:
            raise IntentError("wait_invalid")
        end = time.monotonic() + wait_ms / 1000
        uri = f"{self.path.resolve().as_uri()}?mode=ro"
        while True:
            busy_budget = max(0.0, min(5.0, end - time.monotonic()))
            with closing(sqlite3.connect(uri, uri=True, timeout=busy_budget, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                self._binding(db, binding)
                if scope is None:
                    row = self._intent(db, intent_id)
                elif isinstance(intent_id, str) and _HEX.fullmatch(intent_id):
                    row = db.execute("SELECT * FROM kwi_intent WHERE id=? AND endpoint=? AND epoch=?",
                                     (intent_id, binding.endpoint, binding.epoch)).fetchone()
                else:
                    raise IntentError("intent_unknown")
                if scope is not None and (row is None or not row["session"]):
                    # Before Post pairs (or for an unknown ID), reveal only a generic pending state.
                    status = "pending_verification"
                else:
                    if (row["endpoint"] != binding.endpoint or row["epoch"] != binding.epoch
                            or (row["session"] and row["session"] != binding.session_digest)):
                        raise IntentError("receipt_scope_unverified")
                    if scope is not None and scope != (json.loads(row["args"]).get("taskId"), row["attempt"]):
                        raise IntentError("receipt_scope_unverified")
                    if db.execute("SELECT 1 FROM kwi_coordinator_approval WHERE intent_id=?",
                                  (row["id"],)).fetchone():
                        # The intent DB cannot check coordinator-side binding and proof revocation.
                        return {"status": "coordinator_channel_required"}
                    if row["terminal"]:
                        return json.loads(row["terminal"])
                    if row["state"] == "rejected":
                        return {"status": "rejected", "reason_code": "missing_pre_proof"}
                    if row["state"] == "expired" or (row["expires"] <= self.clock()
                            and row["state"] != "awaiting_coordinator_commit"):
                        reason = "approval_timeout" if row["session"] else "expired_post_hook"
                        return {"status": "expired", "reason_code": reason}
                    status = row["state"]
            remaining = end - time.monotonic()
            if remaining <= 0:
                return {"status": status}
            time.sleep(min(0.05, remaining))


def shared_receipt_stub() -> dict:
    """The shared MCP transport has no receipt reader or ledger reference."""
    return {"status": "rejected", "reason_code": "host_session_channel_required"}


def scoped_hook_receipt(ledger: IntentLedger, binding: Binding, scope: tuple[str, int],
                        intent_id: str, *, wait_ms: int = 0) -> dict:
    """Format a response for the session-bound PreToolUse relay.

    The protected adapter must independently resolve the binding and task scope.
    Neither may be deserialized from tool input.
    """
    try:
        if (not isinstance(binding, Binding) or not isinstance(scope, tuple) or len(scope) != 2
                or not isinstance(scope[0], str) or not scope[0]
                or type(scope[1]) is not int or scope[1] < 1
                or type(wait_ms) is not int or not 0 <= wait_ms <= 20000):
            raise IntentError("receipt_scope_unverified")
        reply = ledger.read_result(binding, intent_id, wait_ms=wait_ms, scope=scope)
    except (IntentError, sqlite3.Error):
        reply = {"status": "rejected", "reason_code": "receipt_scope_unverified"}
    encoded = receipt_bytes(reply)
    reason = encoded.decode("utf-8")
    if len(encoded) > 32_000 or len(reason.encode("utf-16-le")) > 96_000:
        reason = '{"status":"rejected","reason_code":"receipt_unavailable"}'
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}
