"""Messages, conclusions, decisions, controlled-op readback, and approvals mixin extracted from the canonical store."""
from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any, Iterable

from trisession.readable_diff import redact_secrets_only

from .artifacts import normalize_artifact_type


class StoreMessagesMixin:
    # ── Messages & Approvals ───────────────────────────────────────────────────

    def add_message(
        self,
        task_ref: str,
        *,
        project_id: str = "",
        sender_role: str = "user",
        msg_kind: str = "user_followup",
        body: str,
        recipient_role: str = "",
        reply_to_id: int | None = None,
        delivery_state: str = "local_note",
        delivery_reason: str = "",
        source_kind: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from .store import StoreError, _json_dumps, _json_loads, utcnow
        clean = str(body or "").strip()[:4000]
        if not clean:
            raise StoreError("message_empty", "消息不能为空")
        eff_recipient = str(recipient_role or "").strip().lower()
        eff_delivery = str(delivery_state or "local_note").strip().lower()
        if eff_delivery not in ("local_note", "queued", "delivered", "undelivered"):
            eff_delivery = "local_note"
        eff_reason = str(delivery_reason or ("local_workbench_note" if eff_delivery == "local_note" else "")).strip()
        eff_source = str(source_kind or ("user" if sender_role == "user" else "member")).strip().lower()
        if eff_source not in ("user", "member", "lead_summary", "system", "decision"):
            eff_source = "user"
        now = utcnow()
        delivered_at = now if eff_delivery == "delivered" else None
        meta_obj = dict(meta or {})
        with self._tx() as (conn, pending):
            row = self._resolve_run_row(conn, task_ref)
            if row and project_id and str(row["project_id"]) != str(project_id):
                raise StoreError("project_mismatch", "任务不属于指定项目，禁止跨项目写入消息", status=403)
            pid = project_id or (row["project_id"] if row else "")
            ref = row["task_ref"] if row else task_ref
            eff_reply_id: int | None = None
            if reply_to_id is not None:
                if isinstance(reply_to_id, bool) or not isinstance(reply_to_id, int) or reply_to_id <= 0:
                    raise StoreError("invalid_reply_target", "replyToId 必须为正整数", status=400)
                parent_row = conn.execute(
                    "SELECT id, task_ref, project_id FROM messages WHERE id = ?",
                    (reply_to_id,),
                ).fetchone()
                if not parent_row or str(parent_row["task_ref"]) != str(ref) or (pid and parent_row["project_id"] and str(parent_row["project_id"]) != str(pid)):
                    raise StoreError("invalid_reply_target", "引用的消息不存在或属于其他会话", status=400)
                eff_reply_id = int(parent_row["id"])
            # P1-5: Re-verify run status & recipient reachability atomically inside the write transaction!
            downgraded_undelivered = False
            if eff_delivery == "queued" and row is not None:
                run_st = str(row["status"] or "")
                if run_st in ("accepted", "failed", "cancelled", "ready_to_accept"):
                    eff_delivery = "undelivered"
                    eff_reason = f"task_{run_st}"
                    downgraded_undelivered = True
                elif eff_recipient:
                    t_rows = conn.execute(
                        "SELECT status, assigned_role, eligible_roles_json FROM tasks WHERE run_id = ?",
                        (row["run_id"],),
                    ).fetchall()
                    reachable: set[str] = set()
                    for tr in t_rows:
                        tst = str(tr["status"] or "")
                        if tst in ("running", "verifying") and tr["assigned_role"]:
                            reachable.add(str(tr["assigned_role"]).strip().lower())
                        elif tst == "queued":
                            for er in _json_loads(tr["eligible_roles_json"], []):
                                if str(er).strip():
                                    reachable.add(str(er).strip().lower())
                    if eff_recipient not in reachable:
                        eff_delivery = "undelivered"
                        eff_reason = "no_remaining_turn_for_role"
                        downgraded_undelivered = True
            cur = conn.execute(
                "INSERT INTO messages(project_id, task_ref, sender_role, msg_kind, body, recipient_role, "
                "reply_to_id, delivery_state, delivery_reason, delivered_at, source_kind, meta_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pid, ref, sender_role, msg_kind, clean, eff_recipient,
                    eff_reply_id, eff_delivery, eff_reason, delivered_at, eff_source, _json_dumps(meta_obj), now,
                ),
            )
            msg = {
                "id": int(cur.lastrowid),
                "messageId": int(cur.lastrowid),
                "projectId": pid,
                "taskRef": ref,
                "senderRole": sender_role,
                "sender_role": sender_role,
                "msgKind": msg_kind,
                "msg_kind": msg_kind,
                "kind": msg_kind,
                "body": clean,
                "recipientRole": eff_recipient,
                "recipient_role": eff_recipient,
                "replyToId": eff_reply_id,
                "reply_to_id": eff_reply_id,
                "deliveryState": eff_delivery,
                "delivery_state": eff_delivery,
                "deliveryReason": eff_reason,
                "delivery_reason": eff_reason,
                "deliveredAt": delivered_at,
                "delivered_at": delivered_at,
                "sourceKind": eff_source,
                "source_kind": eff_source,
                "meta": meta_obj,
                "createdAt": now,
                "created_at": now,
            }
            if row:
                conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (now, row["run_id"]))
            self._append_event(
                conn, pending,
                kind="user_followup" if sender_role == "user" else "lead_summary",
                project_id=pid, task_ref=ref, sender_role=sender_role, text=clean[:400],
                meta={
                    "messageId": msg["id"],
                    "recipientRole": eff_recipient,
                    "replyToId": eff_reply_id,
                    "deliveryState": eff_delivery,
                    "deliveryReason": eff_reason,
                    "deliveryMode": "local_workbench_note" if eff_delivery == "local_note" else eff_delivery,
                    "deliveredToHosts": eff_delivery == "delivered",
                    "sourceKind": eff_source,
                    "truncated": len(clean) > 400,
                    "fullLength": len(clean),
                },
            )
            if downgraded_undelivered:
                self._append_event(
                    conn, pending,
                    kind="mention_undelivered",
                    project_id=pid,
                    task_ref=ref,
                    sender_role="system",
                    text=f"@{eff_recipient or '目标端'} 定向消息 #{msg['id']} 未送达（{eff_reason}）",
                    meta={
                        "messageId": msg["id"],
                        "recipientRole": eff_recipient,
                        "deliveryState": "undelivered",
                        "deliveryReason": eff_reason,
                    },
                )
            return msg

    def list_messages(self, task_ref: str, *, since_id: int = 0, limit: int = 100, project_id: str = "") -> list[dict[str, Any]]:
        from .store import StoreError, _json_loads
        with self._read() as conn:
            row = self._resolve_run_row(conn, task_ref)
            if row and project_id and str(row["project_id"]) != str(project_id):
                raise StoreError("project_mismatch", "任务不属于指定项目，禁止跨项目读取消息", status=403)
            ref = row["task_ref"] if row else task_ref
            if project_id:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE task_ref = ? AND project_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                    (ref, project_id, int(since_id), int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE task_ref = ? AND id > ? ORDER BY id ASC LIMIT ?",
                    (ref, int(since_id), int(limit)),
                ).fetchall()
            out = []
            for r in rows:
                keys = set(r.keys())
                rec_role = str(r["recipient_role"] or "") if "recipient_role" in keys else ""
                rep_id = r["reply_to_id"] if "reply_to_id" in keys else None
                d_state = str(r["delivery_state"] or "local_note") if "delivery_state" in keys else "local_note"
                d_reason = str(r["delivery_reason"] or "") if "delivery_reason" in keys else ""
                d_at = r["delivered_at"] if "delivered_at" in keys else None
                s_kind = str(r["source_kind"] or ("user" if r["sender_role"] == "user" else "member")) if "source_kind" in keys else "user"
                meta_val = _json_loads(r["meta_json"], {}) if "meta_json" in keys else {}
                out.append({
                    "id": int(r["id"]),
                    "messageId": int(r["id"]),
                    "projectId": r["project_id"],
                    "taskRef": r["task_ref"],
                    "senderRole": r["sender_role"],
                    "sender_role": r["sender_role"],
                    "msgKind": r["msg_kind"],
                    "msg_kind": r["msg_kind"],
                    "kind": r["msg_kind"],
                    "body": r["body"],
                    "recipientRole": rec_role,
                    "recipient_role": rec_role,
                    "replyToId": int(rep_id) if rep_id is not None else None,
                    "reply_to_id": int(rep_id) if rep_id is not None else None,
                    "deliveryState": d_state,
                    "delivery_state": d_state,
                    "deliveryReason": d_reason,
                    "delivery_reason": d_reason,
                    "deliveredAt": d_at,
                    "delivered_at": d_at,
                    "sourceKind": s_kind,
                    "source_kind": s_kind,
                    "meta": meta_val if isinstance(meta_val, dict) else {},
                    "createdAt": r["created_at"],
                    "created_at": r["created_at"],
                })
            return out

    def peek_queued_messages_for_role(self, task_ref: str, role: str) -> list[dict[str, Any]]:
        """Read-only peek of queued `@mention` messages for `(task_ref, role)` without mutating delivery state."""
        target_role = str(role or "").strip().lower()
        if not task_ref or not target_role:
            return []
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE task_ref = ? AND LOWER(recipient_role) = ? AND delivery_state = 'queued' ORDER BY id ASC",
                (task_ref, target_role),
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "messageId": int(r["id"]),
                    "projectId": r["project_id"],
                    "taskRef": r["task_ref"],
                    "senderRole": r["sender_role"],
                    "recipientRole": target_role,
                    "body": r["body"],
                    "deliveryState": "queued",
                }
                for r in rows
            ]

    def confirm_messages_delivered(self, message_ids: Iterable[int], *, role: str) -> list[dict[str, Any]]:
        """Atomically mark ONLY actually-sent message IDs as `delivered` and emit `mention_delivered` events."""
        from .store import utcnow
        target_role = str(role or "").strip().lower()
        ids = [int(x) for x in message_ids if isinstance(x, int) and x > 0]
        if not ids or not target_role:
            return []
        now = utcnow()
        with self._tx() as (conn, pending):
            delivered: list[dict[str, Any]] = []
            for mid in ids:
                r = conn.execute(
                    "SELECT * FROM messages WHERE id = ? AND LOWER(recipient_role) = ? AND delivery_state = 'queued'",
                    (mid, target_role),
                ).fetchone()
                if not r:
                    continue
                cur = conn.execute(
                    "UPDATE messages SET delivery_state = 'delivered', delivery_reason = 'delivered_at_safe_boundary', delivered_at = ? "
                    "WHERE id = ? AND delivery_state = 'queued'",
                    (now, mid),
                )
                if cur.rowcount != 1:
                    continue
                delivered.append({
                    "id": mid,
                    "messageId": mid,
                    "projectId": r["project_id"],
                    "taskRef": r["task_ref"],
                    "senderRole": r["sender_role"],
                    "recipientRole": target_role,
                    "body": r["body"],
                    "deliveryState": "delivered",
                    "deliveryReason": "delivered_at_safe_boundary",
                    "deliveredAt": now,
                })
                self._append_event(
                    conn, pending,
                    kind="mention_delivered",
                    project_id=r["project_id"],
                    task_ref=r["task_ref"],
                    sender_role=target_role,
                    text=f"@{target_role} 已在安全边界接收定向消息 #{mid}",
                    meta={"messageId": mid, "recipientRole": target_role, "deliveryState": "delivered", "deliveredAt": now},
                )
            return delivered

    def consume_queued_messages_for_role(self, task_ref: str, role: str) -> list[dict[str, Any]]:
        """Atomically deliver queued @mention messages for `(task_ref, role)` at a safe turn boundary."""
        peeked = self.peek_queued_messages_for_role(task_ref, role)
        if not peeked:
            return []
        return self.confirm_messages_delivered([m["messageId"] for m in peeked], role=role)

    def _settle_unreachable_queued_mentions_conn(
        self,
        conn: sqlite3.Connection,
        pending: list[dict[str, Any]],
        run_id: str,
        task_ref: str,
        *,
        now: str,
        reason_override: str = "",
        force_all: bool = False,
    ) -> None:
        """Settle queued @mentions that can no longer be received (lost election, task ready_to_accept/terminal/cancelled)."""
        from .store import _json_loads
        q_rows = conn.execute(
            "SELECT * FROM messages WHERE task_ref = ? AND delivery_state = 'queued' ORDER BY id ASC",
            (task_ref,),
        ).fetchall()
        if not q_rows:
            return
        run_row = conn.execute("SELECT status, project_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        run_status = str(run_row["status"] or "") if run_row else "cancelled"
        terminal_or_ready = force_all or run_status in ("ready_to_accept", "accepted", "failed", "cancelled")
        reachable_roles: set[str] = set()
        if not terminal_or_ready:
            t_rows = conn.execute(
                "SELECT status, assigned_role, eligible_roles_json FROM tasks WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            for tr in t_rows:
                st = str(tr["status"] or "")
                if st in ("running", "verifying") and tr["assigned_role"]:
                    reachable_roles.add(str(tr["assigned_role"]).strip().lower())
                elif st == "queued":
                    for er in _json_loads(tr["eligible_roles_json"], []):
                        if str(er).strip():
                            reachable_roles.add(str(er).strip().lower())
        for mr in q_rows:
            rec_role = str(mr["recipient_role"] or "").strip().lower()
            if not terminal_or_ready and rec_role in reachable_roles:
                continue
            reason = reason_override or (f"task_{run_status}" if terminal_or_ready else "no_remaining_turn_for_role")
            mid = int(mr["id"])
            conn.execute(
                "UPDATE messages SET delivery_state = 'undelivered', delivery_reason = ? WHERE id = ? AND delivery_state = 'queued'",
                (reason, mid),
            )
            self._append_event(
                conn, pending,
                kind="mention_undelivered",
                project_id=mr["project_id"],
                task_ref=mr["task_ref"],
                sender_role="system",
                text=f"@{rec_role or '目标端'} 定向消息 #{mid} 未送达（{reason}）",
                meta={"messageId": mid, "recipientRole": rec_role, "deliveryState": "undelivered", "deliveryReason": reason},
            )

    def requeue_delivered_messages(self, message_ids: Iterable[int]) -> None:
        """Roll back `delivered` mentions to `queued` when worker spawn failed before executing."""
        ids = [int(x) for x in message_ids if isinstance(x, int) and x > 0]
        if not ids:
            return
        with self._tx() as (conn, _):
            for mid in ids:
                conn.execute(
                    "UPDATE messages SET delivery_state = 'queued', delivery_reason = 'requeued_after_launch_failure', delivered_at = NULL "
                    "WHERE id = ? AND delivery_state = 'delivered'",
                    (mid,),
                )

    def get_task_conclusions(self, task_ref: str, *, project_id: str = "") -> dict[str, Any]:
        """Project persisted run cards, dispatches, reviews, approvals, and events into conclusions, versioned decisions, and a zero-model brief."""
        from .store import StoreError, _json_loads
        with self._read() as conn:
            row = self._resolve_run_row(conn, task_ref)
            if not row:
                return {
                    "conclusions": [],
                    "decisions": [],
                    "gateStates": {},
                    "issueVersion": 1,
                    "artifactType": "code",
                    "artifactAcceptance": None,
                    "brief": {
                        "changed": [],
                        "pendingDecisions": [],
                        "blocked": [],
                        "nextSteps": [],
                        "issueVersion": 1,
                        "generatedFromSeq": 0,
                        "modelCalls": 0,
                    },
                }
            if project_id and str(row["project_id"]) != str(project_id):
                raise StoreError("project_mismatch", "任务不属于指定项目", status=403)
            run_id = row["run_id"]
            ref = row["task_ref"]
            row_keys = set(row.keys())
            issue_version = int(row["issue_version"] or 1) if "issue_version" in row_keys else 1
            artifact_type = normalize_artifact_type(row["artifact_type"] if "artifact_type" in row_keys else "code")
            artifact_spec = _json_loads(row["artifact_spec_json"], {}) if "artifact_spec_json" in row_keys else {}
            artifact_acceptance = _json_loads(row["acceptance_evidence_json"], None) if "acceptance_evidence_json" in row_keys else None
            if artifact_acceptance == {}:
                artifact_acceptance = None
            spec_obj = _json_loads(row["spec_json"], {})
            if not isinstance(spec_obj, dict):
                spec_obj = {}

            tasks = conn.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run_id,)).fetchall()
            approvals = conn.execute(
                "SELECT * FROM approvals WHERE task_ref = ? ORDER BY created_at ASC",
                (ref,),
            ).fetchall()
            decision_events = conn.execute(
                "SELECT seq, ts, meta_json FROM events WHERE task_ref = ? AND kind = 'decision_confirmed' ORDER BY seq ASC",
                (ref,),
            ).fetchall()
            max_seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE task_ref = ?",
                (ref,),
            ).fetchone()
            max_seq = int(max_seq_row["max_seq"]) if max_seq_row else 0

            conclusions: list[dict[str, Any]] = []
            changed_lines: list[str] = []
            blocked_lines: list[str] = []
            next_steps: list[str] = []

            for t in tasks:
                disp = conn.execute(
                    "SELECT * FROM dispatches WHERE run_id = ? AND card_id = ? ORDER BY rowid DESC LIMIT 1",
                    (run_id, t["card_id"]),
                ).fetchone()
                delivery = _json_loads(t["delivery_json"], {}) if t["delivery_json"] else {}
                vf = _json_loads(t["verify_failure_json"], None) if t["verify_failure_json"] else None
                files = list(delivery.get("changedFiles") or []) if isinstance(delivery, dict) else []
                summary = ""
                if disp and disp["summary"]:
                    summary = str(disp["summary"]).strip()
                elif t["reason_zh"]:
                    summary = str(t["reason_zh"]).strip()
                elif t["status"] == "passed":
                    summary = f"已完成 {t['title']}"
                if t["status"] in ("passed", "failed_exhausted", "blocked_failed") or summary:
                    badge = (
                        "已交回成果" if t["status"] == "passed"
                        else ("需协助 / 受阻" if t["status"] in ("failed_exhausted", "blocked_failed") else "执行中")
                    )
                    conclusions.append({
                        "receiptId": f"card:{ref}:{t['card_id']}:att:{int(t['attempt'])}",
                        "cardId": t["card_id"],
                        "roleId": str(t["assigned_role"] or (disp["role"] if disp else "") or row["lead_role"]),
                        "title": t["title"],
                        "summary": summary or t["title"],
                        "conclusion": summary or t["title"],
                        "files": files,
                        "checkPassed": t["status"] == "passed",
                        "checkText": (
                            "验证通过" if t["status"] == "passed"
                            else (str(vf.get("summary") or t["reason_zh"] or t["reason_code"] or "验证未通过") if isinstance(vf, dict) else str(t["reason_zh"] or t["reason_code"] or ""))
                        ),
                        "modelLabel": str(disp["actual_model"] or "") if disp else "",
                        "badgeText": badge,
                        "sourceKind": "member",
                        "ts": str(t["ended_at"] or t["updated_at"] or row["updated_at"]),
                    })
                if t["status"] == "passed":
                    changed_lines.append(f"{t['card_id']}（{t['assigned_role'] or '执行端'}）已通过验证")
                elif t["status"] in ("failed_exhausted", "blocked_failed"):
                    blocked_lines.append(f"{t['card_id']} 受阻：{t['reason_zh'] or t['reason_code'] or t['status']}")

            review_obj = _json_loads(row["review_result_json"], None)
            raw_reviewers = (
                review_obj.get("reviewers") or review_obj.get("reviews")
                if isinstance(review_obj, dict) else None
            )
            if isinstance(review_obj, dict) and isinstance(raw_reviewers, list) and raw_reviewers:
                rev_ts = str(review_obj.get("createdAt") or review_obj.get("completedAt") or row["updated_at"])
                overall_v = str(review_obj.get("verdict") or review_obj.get("overallVerdict") or "done")
                for rev in raw_reviewers:
                    if not isinstance(rev, dict):
                        continue
                    r_role = str(rev.get("role") or "reviewer")
                    verdict = str(rev.get("verdict") or overall_v or "comment")
                    r_sum = str(rev.get("summary") or review_obj.get("summary") or "").strip()
                    conclusions.append({
                        "receiptId": f"review:{ref}:{r_role}:{review_obj.get('reviewId') or rev_ts}",
                        "roleId": r_role,
                        "title": f"独立复核 · {r_role}",
                        "summary": r_sum or f"复核结论：{verdict}",
                        "conclusion": r_sum or f"复核结论：{verdict}",
                        "files": [],
                        "checkPassed": verdict in ("pass", "clean", "ok"),
                        "checkText": f"复核结果：{verdict}",
                        "badgeText": "独立复核",
                        "sourceKind": "review",
                        "ts": rev_ts,
                    })
                changed_lines.append(f"独立复核完成（状态：{overall_v}）")

            # Build version-bound decisions from spec.decisions + ALL confirmed decision events + pending approvals
            confirmed_map: dict[str, dict[str, Any]] = {}
            for ev in decision_events:
                m = _json_loads(ev["meta_json"], {})
                if isinstance(m, dict) and m.get("decisionId"):
                    confirmed_map[str(m["decisionId"])] = {
                        "selectedOption": str(m.get("selectedOption") or ""),
                        "issueVersion": int(m.get("issueVersion") or issue_version),
                        "confirmedAt": ev["ts"],
                        "note": str(m.get("note") or ""),
                    }

            decisions: list[dict[str, Any]] = []
            raw_spec_decisions = spec_obj.get("decisions") if isinstance(spec_obj.get("decisions"), list) else []
            for idx, item in enumerate(raw_spec_decisions):
                if not isinstance(item, dict):
                    continue
                did = str(item.get("decisionId") or item.get("id") or f"dec-{idx + 1}").strip()
                conf = confirmed_map.get(did)
                decisions.append({
                    "decisionId": did,
                    "title": str(item.get("title") or "待确认决定"),
                    "impact": str(item.get("impact") or ""),
                    "options": list(item.get("options") or []),
                    "recommendedOption": str(item.get("recommendedOption") or ""),
                    "blocking": bool(item.get("blocking", True)),
                    "cardIds": list(item.get("cardIds") or []),
                    "status": "confirmed" if conf else "pending",
                    "selectedOption": conf["selectedOption"] if conf else "",
                    "confirmedAt": conf["confirmedAt"] if conf else None,
                    "issueVersion": issue_version,
                    "evidenceRefs": list(item.get("evidenceRefs") or []),
                })

            pending_req_ids: list[str] = []
            for ap in approvals:
                if ap["outcome"] == "queued":
                    pending_req_ids.append(ap["request_id"])
                    decisions.append({
                        "decisionId": f"approval:{ap['request_id']}",
                        "title": ap["title"] or f"待审批：{ap['kind']}",
                        "impact": ap["summary"] or "",
                        "options": [{"id": "approve", "label": "批准"}, {"id": "reject", "label": "拒绝"}],
                        "recommendedOption": "approve",
                        "blocking": True,
                        "status": "pending",
                        "approvalKind": ap["kind"],
                        "requestId": ap["request_id"],
                        "issueVersion": issue_version,
                        "evidenceRefs": [],
                    })

            pending_decisions = [d for d in decisions if d.get("status") == "pending"]
            if row["status"] == "pending_approval":
                next_steps.append("等待你确认开工审批")
            elif row["status"] == "ready_to_accept":
                next_steps.append("所有卡片已收敛，可查看产物并确认验收")
            elif row["status"] == "running":
                next_steps.append("执行端推进中，无需干预")
            elif row["status"] == "accepted":
                next_steps.append("任务已完成验收")
            if pending_decisions:
                next_steps.insert(0, f"有 {len(pending_decisions)} 项待拍板决定需确认")

            gate_states = {
                "status": row["status"],
                "waitingApproval": row["status"] in ("pending_approval", "ready_to_accept") or bool(pending_req_ids),
                "pendingRequestIds": pending_req_ids,
                "artifactType": artifact_type,
                "issueVersion": issue_version,
            }
            return {
                "conclusions": conclusions,
                "decisions": decisions,
                "gateStates": gate_states,
                "issueVersion": issue_version,
                "artifactType": artifact_type,
                "artifactSpec": artifact_spec,
                "artifactAcceptance": artifact_acceptance,
                "brief": {
                    "changed": changed_lines[:8],
                    "pendingDecisions": [
                        {"decisionId": d["decisionId"], "title": d["title"], "impact": d.get("impact", "")}
                        for d in pending_decisions[:6]
                    ],
                    "blocked": blocked_lines[:6],
                    "nextSteps": next_steps[:4],
                    "issueVersion": issue_version,
                    "generatedFromSeq": max_seq,
                    "modelCalls": 0,
                },
            }

    def confirm_task_decision(
        self,
        task_ref: str,
        *,
        project_id: str = "",
        decision_id: str,
        selected_option: str,
        expected_issue_version: int,
        note: str = "",
    ) -> dict[str, Any]:
        """Confirm a decision strictly bound to `expected_issue_version` (rejects stale replies with 409)."""
        from .store import StoreError, TERMINAL_RUN_STATES, _json_dumps, _json_loads, utcnow
        did = str(decision_id or "").strip()
        opt = str(selected_option or "").strip()
        if not did or not opt:
            raise StoreError("invalid_decision_payload", "decisionId 与 selectedOption 不能为空", status=400)
        if did.startswith("approval:"):
            raise StoreError("use_approval_endpoint", "审批单请通过原审批入口处理，不经由讨论拍板接口", status=400)
        if isinstance(expected_issue_version, bool) or not isinstance(expected_issue_version, int) or expected_issue_version < 1:
            raise StoreError("invalid_issue_version", "expectedIssueVersion 必须为正整数", status=400)
        now = utcnow()
        with self._tx() as (conn, pending):
            row = self._resolve_run_row(conn, task_ref)
            if not row:
                raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
            if project_id and str(row["project_id"]) != str(project_id):
                raise StoreError("project_mismatch", "任务不属于指定项目", status=403)
            if row["archived"] or row["status"] in TERMINAL_RUN_STATES:
                raise StoreError("run_already_terminal", "已结束或已归档的任务无法再确认决定", status=409)
            cur_ver = int(row["issue_version"] or 1)
            if cur_ver != expected_issue_version:
                raise StoreError(
                    "stale_issue_version",
                    f"议题版本已更新（当前 v{cur_ver}，提交为 v{expected_issue_version}），旧选择已自动失效",
                    status=409,
                    details={"currentIssueVersion": cur_ver, "expectedIssueVersion": expected_issue_version},
                )
            spec_obj = _json_loads(row["spec_json"], {})
            raw_decs = spec_obj.get("decisions") if isinstance(spec_obj, dict) and isinstance(spec_obj.get("decisions"), list) else []
            target_dec = None
            for idx, item in enumerate(raw_decs):
                if isinstance(item, dict):
                    item_id = str(item.get("decisionId") or item.get("id") or f"dec-{idx + 1}").strip()
                    if item_id == did:
                        target_dec = item
                        break
            if target_dec is None:
                raise StoreError("decision_not_found", f"未找到待确认决定: {did}", status=404)
            # Check not already confirmed
            prev_decs = conn.execute(
                "SELECT meta_json FROM events WHERE task_ref = ? AND kind = 'decision_confirmed'",
                (row["task_ref"],),
            ).fetchall()
            for pe in prev_decs:
                pm = _json_loads(pe["meta_json"], {})
                if isinstance(pm, dict) and str(pm.get("decisionId") or "") == did:
                    raise StoreError("decision_already_confirmed", f"决定 {did} 已确认，不可重复覆盖", status=409)
            # P1-3: Always require non-empty declared options and verify selectedOption belongs to them!
            raw_opts = target_dec.get("options") if isinstance(target_dec.get("options"), list) else []
            allowed_opts = [
                (o.strip() if isinstance(o, str) else str(o.get("id") or o.get("label") or "").strip())
                for o in raw_opts
                if (isinstance(o, str) and o.strip()) or (isinstance(o, dict) and str(o.get("id") or o.get("label") or "").strip())
            ]
            if not allowed_opts:
                raise StoreError("invalid_decision_options", f"决定 {did} 缺少有效选项，禁止任意确认", status=400)
            if opt not in allowed_opts:
                raise StoreError("invalid_decision_option", f"无效的决定选项: {opt}", status=400, details={"allowedOptions": allowed_opts})
            next_ver = cur_ver + 1
            cur_upd = conn.execute(
                "UPDATE runs SET issue_version = ?, updated_at = ? WHERE run_id = ? AND issue_version = ?",
                (next_ver, now, row["run_id"], cur_ver),
            )
            if cur_upd.rowcount != 1:
                raise StoreError("stale_issue_version", "并发更新导致议题版本已变化，请刷新重试", status=409)
            clean_note = str(note or "").strip()[:300]
            body = f"已确认决定 [{did}]：{opt}" + (f"（{clean_note}）" if clean_note else "")
            conn.execute(
                "INSERT INTO messages(project_id, task_ref, sender_role, msg_kind, body, recipient_role, "
                "delivery_state, delivery_reason, delivered_at, source_kind, meta_json, created_at) "
                "VALUES (?, ?, 'user', 'decision_confirmed', ?, '', 'delivered', 'decision_confirmed', ?, 'decision', ?, ?)",
                (
                    row["project_id"], row["task_ref"], body, now,
                    _json_dumps({"decisionId": did, "selectedOption": opt, "issueVersion": next_ver, "note": clean_note}),
                    now,
                ),
            )
            self._append_event(
                conn, pending,
                kind="decision_confirmed",
                project_id=row["project_id"],
                task_ref=row["task_ref"],
                sender_role="user",
                text=body,
                meta={"decisionId": did, "selectedOption": opt, "issueVersion": next_ver, "note": clean_note},
            )
            return {
                "taskRef": row["task_ref"],
                "projectId": row["project_id"],
                "decisionId": did,
                "selectedOption": opt,
                "issueVersion": next_ver,
                "confirmedAt": now,
            }

    def _compute_reopened_tasks_locked(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        root_tasks: list[sqlite3.Row],
        downstream_rows: list[sqlite3.Row],
    ) -> list[sqlite3.Row]:
        """Single source of truth for the exact set of tasks that will transition to `queued` on retry/rework.

        A failed downstream card (e.g. `blocked_failed` with `readback_required_before_retry`, NOT
        `upstream_dependency_failed`) will NOT be reopened by retrying an upstream card, so it MUST NOT
        appear here and its single-use readback grant MUST NOT be consumed.
        """
        from .store import _json_loads
        all_rows = conn.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run_id,)).fetchall()
        by_cid = {str(r["card_id"]): r for r in all_rows}
        sim_status: dict[str, str] = {str(r["card_id"]): str(r["status"] or "") for r in all_rows}
        reopen_set: set[str] = set()

        for rt in root_tasks:
            cid = str(rt["card_id"])
            reopen_set.add(cid)
            sim_status[cid] = "queued"

        for dr in downstream_rows:
            cid = str(dr["card_id"])
            if sim_status.get(cid) in ("passed", "running", "verifying"):
                reopen_set.add(cid)
                sim_status[cid] = "queued"

        while True:
            bad_ids = {cid for cid, st in sim_status.items() if st in ("failed_exhausted", "blocked_failed", "cancelled")}
            changed = False
            for r in all_rows:
                cid = str(r["card_id"])
                if sim_status.get(cid) == "blocked_failed" and str(r["reason_code"] or "") == "upstream_dependency_failed":
                    deps = _json_loads(r["depends_on_json"], [])
                    if not any(str(d) in bad_ids for d in deps):
                        sim_status[cid] = "queued"
                        reopen_set.add(cid)
                        changed = True
            if not changed:
                break

        return [by_cid[str(r["card_id"])] for r in all_rows if str(r["card_id"]) in reopen_set]

    def _verify_and_consume_controlled_op_grants_locked(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        candidate_tasks: Iterable[sqlite3.Row],
        *,
        now: str,
    ) -> None:
        """All-or-nothing readback grant verification & consumption for controlled_op re-open (root + executed dependents)."""
        from .store import StoreError, _json_dumps, _json_loads
        if "artifact_type" not in row.keys() or normalize_artifact_type(row["artifact_type"]) != "controlled_op":
            return
        run_id = row["run_id"]
        acc_ev = _json_loads(row["acceptance_evidence_json"], {}) if "acceptance_evidence_json" in row.keys() else {}
        if not isinstance(acc_ev, dict):
            acc_ev = {}
        grants = acc_ev.get("readbackGrants") if isinstance(acc_ev.get("readbackGrants"), dict) else {}

        seen_cids: set[str] = set()
        to_consume: list[tuple[str, dict[str, Any]]] = []
        missing: list[dict[str, Any]] = []
        for t in candidate_tasks:
            cid = str(t["card_id"])
            if cid in seen_cids:
                continue
            seen_cids.add(cid)
            att = int(t["attempt"] or 0)
            latest_disp = conn.execute(
                "SELECT dispatch_id, attempt, status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
                "WHERE run_id = ? AND card_id = ? ORDER BY rowid DESC LIMIT 1",
                (run_id, cid),
            ).fetchone()
            # Never-executed downstream cards (attempt == 0 and no dispatch row) need no readback grant.
            if att <= 0 and latest_disp is None:
                continue
            if (
                t["active_dispatch_id"] is not None
                or str(t["status"] or "") in ("running", "verifying")
                or latest_disp is None
                or str(latest_disp["status"] or "") in ("running", "verifying")
                or self._is_dispatch_drain_held(latest_disp)
            ):
                missing.append({"cardId": cid, "attempt": att, "reason": "card_still_running_or_unsettled"})
                continue
            latest_did = str(latest_disp["dispatch_id"])
            grant_key = f"{cid}:{att}"
            grant = grants.get(grant_key) if isinstance(grants.get(grant_key), dict) else None
            if (
                not grant
                or grant.get("readbackVerified") is not True
                or str(grant.get("readbackState") or "").strip().lower() != "confirmed_not_applied"
                or grant.get("used") is True
                or str(grant.get("dispatchId") or "") != latest_did
            ):
                missing.append({"cardId": cid, "attempt": att, "dispatchId": latest_did, "reason": "readback_missing_or_used"})
                continue
            to_consume.append((grant_key, grant))

        if missing:
            missing_desc = ", ".join(f"{m['cardId']}:attempt={m['attempt']}" for m in missing)
            raise StoreError(
                "readback_required_before_retry",
                f"受控外部操作重排涉及的已执行卡片缺少有效未消费回读授权（{missing_desc}），已整体拒绝且未消耗任何已有授权",
                status=409,
                details={"missingCards": missing},
            )
        if not to_consume:
            return
        for gk, g_obj in to_consume:
            g_copy = dict(g_obj)
            g_copy["used"] = True
            g_copy["usedAt"] = now
            grants[gk] = g_copy
        acc_ev["readbackGrants"] = grants
        conn.execute(
            "UPDATE runs SET acceptance_evidence_json = ?, updated_at = ? WHERE run_id = ?",
            (_json_dumps(acc_ev), now, run_id),
        )

    def record_controlled_op_readback(
        self,
        task_ref: str,
        *,
        project_id: str = "",
        card_id: str = "",
        attempt: int | None = None,
        dispatch_id: str = "",
        readback_verified: bool,
        readback_state: str,
        readback_summary: str = "",
        expected_readback_rev: int | None = None,
        outcome: str = "",
    ) -> dict[str, Any]:
        """Register explicit versioned operator readback bound to `(task_ref, card_id, attempt, dispatch_id)`."""
        from .store import StoreError, utcnow
        resolved_ref = self._resolve_task_ref_unlocked(task_ref)
        if not resolved_ref:
            raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
        raw_rb = str(readback_state or "").strip().lower()
        rb_state = "confirmed" if raw_rb == "confirmed_applied" else raw_rb
        if rb_state not in ("confirmed_not_applied", "confirmed", "unknown"):
            raise StoreError("invalid_readback_state", f"无效的回读状态: {readback_state}", status=400)
        now = utcnow()
        with self._get_accept_lock(resolved_ref):
            return self._record_controlled_op_readback_locked(
                resolved_ref,
                task_ref_raw=task_ref,
                project_id=project_id,
                card_id=card_id,
                attempt=attempt,
                dispatch_id=dispatch_id,
                readback_verified=readback_verified,
                rb_state=rb_state,
                readback_summary=readback_summary,
                expected_readback_rev=expected_readback_rev,
                outcome=outcome,
                try_finalize_accept=False,
                now=now,
            )

    def _record_controlled_op_readback_locked(
        self,
        resolved_ref: str,
        *,
        task_ref_raw: str,
        project_id: str,
        card_id: str,
        attempt: int | None,
        dispatch_id: str = "",
        readback_verified: bool,
        rb_state: str,
        readback_summary: str,
        expected_readback_rev: int | None = None,
        outcome: str = "",
        try_finalize_accept: bool = False,
        accept_verdict: dict[str, Any] | None = None,
        now: str,
    ) -> dict[str, Any]:
        from .store import StoreError, _json_dumps, _json_loads
        clean_cid = str(card_id or "").strip()
        clean_did = str(dispatch_id or "").strip()
        if not clean_cid or (attempt is None and not clean_did):
            raise StoreError(
                "readback_identity_required",
                "登记回读或验收必须显式携带观察时的 cardId 以及 attempt 或 dispatchId，禁止自动绑定到最新尝试",
                status=400,
            )
        if attempt is not None and (isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1):
            raise StoreError("invalid_readback_attempt", f"无效的 attempt 值: {attempt}", status=400)
        if expected_readback_rev is not None and (
            isinstance(expected_readback_rev, bool) or not isinstance(expected_readback_rev, int) or expected_readback_rev < 0
        ):
            raise StoreError("invalid_readback_rev", f"无效的 expectedReadbackRev: {expected_readback_rev}", status=400)
        eff_expected_rev = 0 if expected_readback_rev is None else int(expected_readback_rev)
        clean_summary = redact_secrets_only(str(readback_summary or "").strip())[:500]
        norm_outcome = str(outcome or "").strip().lower()
        if rb_state == "confirmed" and bool(readback_verified) and not norm_outcome and not try_finalize_accept:
            norm_outcome = "applied"
        _ok_outcomes = frozenset(("ok", "success", "succeeded", "completed", "applied"))

        with self._tx() as (conn, pending):
            row = self._resolve_run_row(conn, resolved_ref)
            if not row:
                raise StoreError("task_not_found", f"未找到任务: {task_ref_raw}", status=404)
            if project_id and str(row["project_id"]) != str(project_id):
                raise StoreError("project_mismatch", "任务不属于指定项目", status=403)
            atype = normalize_artifact_type(row["artifact_type"] if "artifact_type" in row.keys() else "code")
            if atype != "controlled_op":
                raise StoreError("not_controlled_op", "仅 controlled_op 任务支持登记外部回读状态", status=400)
            if row["archived"] or row["status"] in ("accepted", "cancelled"):
                raise StoreError("run_already_terminal", "已验收、已取消或已归档的任务无法登记回读", status=409)
            if try_finalize_accept:
                if row["status"] != "ready_to_accept":
                    raise StoreError(
                        "invalid_task_state_for_acceptance",
                        f"当前任务状态 ({row['status']}) 不可执行产物验收，仅 ready_to_accept 且未归档任务可验收",
                        status=409,
                    )
                pend_decs, _ = self._decisions_state_conn(conn, row)
                if pend_decs:
                    raise StoreError(
                        "pending_decisions_unresolved",
                        f"尚有 {len(pend_decs)} 项待拍板决定未确认，无法完成最终验收",
                        status=409,
                        details={"pendingDecisionIds": [d["decisionId"] for d in pend_decs]},
                    )

            tasks = conn.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (row["run_id"],)).fetchall()
            target_task = next((t for t in tasks if str(t["card_id"]) == clean_cid), None)
            if not target_task:
                raise StoreError("card_not_found", f"未找到指定卡片: {clean_cid}", status=404)
            eff_cid = str(target_task["card_id"])
            cur_att = int(target_task["attempt"] or 0)
            if cur_att < 1:
                raise StoreError("readback_card_not_executed", f"卡片 {eff_cid} 尚未执行，无法登记回读", status=409)
            if target_task["active_dispatch_id"] is not None or str(target_task["status"] or "") in ("queued", "running", "verifying"):
                raise StoreError(
                    "readback_card_still_running",
                    f"卡片 {eff_cid} 仍在执行或尚未结算，禁止预先登记回读",
                    status=409,
                )
            if try_finalize_accept and str(target_task["status"] or "") != "passed":
                raise StoreError(
                    "readback_card_not_passed",
                    f"卡片 {eff_cid} 当前状态 ({target_task['status']}) 未交回通过，不可确认生效验收",
                    status=409,
                )
            latest_disp = conn.execute(
                "SELECT dispatch_id, attempt, status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
                "WHERE run_id = ? AND card_id = ? ORDER BY rowid DESC LIMIT 1",
                (row["run_id"], eff_cid),
            ).fetchone()
            if (
                latest_disp is None
                or str(latest_disp["status"] or "") in ("running", "verifying")
                or self._is_dispatch_drain_held(latest_disp)
            ):
                raise StoreError(
                    "readback_card_still_running",
                    f"卡片 {eff_cid} 的执行进程尚未完全排空或结算，禁止登记回读",
                    status=409,
                )
            latest_did = str(latest_disp["dispatch_id"])
            if attempt is not None and attempt != cur_att:
                raise StoreError(
                    "readback_attempt_mismatch",
                    f"回读尝试号过期或不匹配（当前 attempt={cur_att}，提交 attempt={attempt}）",
                    status=409,
                    details={"cardId": eff_cid, "currentAttempt": cur_att, "submittedAttempt": attempt},
                )
            if clean_did and clean_did != latest_did:
                raise StoreError(
                    "readback_dispatch_mismatch",
                    f"回读派发标识过期或不匹配（当前 dispatchId={latest_did}，提交={clean_did}）",
                    status=409,
                    details={"cardId": eff_cid, "currentDispatchId": latest_did, "submittedDispatchId": clean_did},
                )
            eff_att = cur_att
            acc_ev = _json_loads(row["acceptance_evidence_json"], {}) if "acceptance_evidence_json" in row.keys() else {}
            if not isinstance(acc_ev, dict):
                acc_ev = {}
            grants = dict(acc_ev.get("readbackGrants")) if isinstance(acc_ev.get("readbackGrants"), dict) else {}
            grant_key = f"{eff_cid}:{eff_att}"
            existing_grant = grants.get(grant_key) if isinstance(grants.get(grant_key), dict) else None
            if existing_grant is not None and existing_grant.get("used") is True:
                raise StoreError(
                    "readback_grant_already_used",
                    f"{eff_cid} (attempt {eff_att}) 的回读授权已被消费，禁止重放或重置",
                    status=409,
                    details={"cardId": eff_cid, "attempt": eff_att, "dispatchId": latest_did},
                )

            # P0-1 & P2-1: Optimistic version check on EVERY write (including initial rev=0 -> rejects non-zero expectedReadbackRev!)
            cur_rev = int(existing_grant.get("readbackRev") or 0) if existing_grant is not None else 0
            idempotent_replay = False
            if eff_expected_rev != cur_rev:
                same_payload = False
                prev_rev = existing_grant.get("prevRev") if existing_grant is not None else None
                if existing_grant is not None:
                    same_payload = (
                        existing_grant.get("readbackVerified") is bool(readback_verified)
                        and str(existing_grant.get("readbackState") or "").strip().lower() == rb_state
                        and str(existing_grant.get("readbackSummary") or "") == clean_summary
                        and str(existing_grant.get("dispatchId") or "") == latest_did
                        and (not norm_outcome or str(existing_grant.get("outcome") or "").strip().lower() == norm_outcome)
                    )
                if existing_grant is not None and prev_rev is not None and int(prev_rev) == eff_expected_rev and same_payload:
                    idempotent_replay = True
                    grant_obj = dict(existing_grant)
                else:
                    raise StoreError(
                        "readback_stale_version",
                        f"{eff_cid} (attempt {eff_att}) 回读版本不匹配（当前 readbackRev={cur_rev}，提交={eff_expected_rev}），拒绝旧观察或错版本写入",
                        status=409,
                        details={
                            "cardId": eff_cid,
                            "attempt": eff_att,
                            "dispatchId": latest_did,
                            "currentReadbackRev": cur_rev,
                            "expectedReadbackRev": eff_expected_rev,
                            "currentReadbackState": str(existing_grant.get("readbackState") or "") if existing_grant is not None else "",
                        },
                    )
            else:
                new_rev = cur_rev + 1
                grant_obj = {
                    "cardId": eff_cid,
                    "attempt": eff_att,
                    "dispatchId": latest_did,
                    "readbackVerified": bool(readback_verified),
                    "readbackState": rb_state,
                    "readbackSummary": clean_summary,
                    "outcome": norm_outcome,
                    "readbackRev": new_rev,
                    "prevRev": cur_rev,
                    "used": False,
                    "recordedAt": now,
                }
                grants[grant_key] = grant_obj
                acc_ev["readbackGrants"] = grants
                acc_ev["lastReadback"] = grant_obj
                conn.execute(
                    "UPDATE runs SET acceptance_evidence_json = ?, updated_at = ? WHERE run_id = ?",
                    (_json_dumps(acc_ev), now, row["run_id"]),
                )
                self._append_event(
                    conn, pending,
                    kind="controlled_op_readback",
                    project_id=row["project_id"],
                    task_ref=row["task_ref"],
                    sender_role="user",
                    text=f"已登记 {eff_cid} (attempt {eff_att}, {latest_did}, r{new_rev}) 回读状态：{rb_state}",
                    meta={
                        "cardId": eff_cid,
                        "attempt": eff_att,
                        "dispatchId": latest_did,
                        "readbackState": rb_state,
                        "readbackVerified": bool(readback_verified),
                        "readbackRev": new_rev,
                    },
                )

            if not try_finalize_accept:
                return {
                    "taskRef": row["task_ref"],
                    "projectId": row["project_id"],
                    "artifactType": "controlled_op",
                    "readbackRecorded": True,
                    "idempotentReplay": idempotent_replay,
                    "accepted": False,
                    "readback": grant_obj,
                    "run": self._project_run_detail_conn(conn, row["task_ref"]),
                }

            # P1-1: Per-card confirmation check — NEVER mark whole run accepted while ANY executed/passed card lacks current confirmed readback!
            remaining_cards: list[dict[str, Any]] = []
            for t_row in tasks:
                t_cid = str(t_row["card_id"])
                t_att = int(t_row["attempt"] or 0)
                t_status = str(t_row["status"] or "")
                t_disp = conn.execute(
                    "SELECT dispatch_id, status FROM dispatches WHERE run_id = ? AND card_id = ? ORDER BY rowid DESC LIMIT 1",
                    (row["run_id"], t_cid),
                ).fetchone()
                # Never-executed card on partial-allowed run needs no external readback
                if t_att <= 0 and t_disp is None and t_status != "passed":
                    continue
                t_did = str(t_disp["dispatch_id"]) if t_disp is not None else ""
                g_key = f"{t_cid}:{t_att}"
                g_row = grants.get(g_key) if isinstance(grants.get(g_key), dict) else None
                g_state = str((g_row or {}).get("readbackState") or "").strip().lower()
                g_out = str((g_row or {}).get("outcome") or "").strip().lower()
                g_ok_disp = bool(g_row and t_did and str(g_row.get("dispatchId") or "") == t_did and g_row.get("used") is not True)
                if t_status == "passed":
                    card_confirmed = (
                        g_ok_disp
                        and g_row.get("readbackVerified") is True
                        and g_state == "confirmed"
                        and g_out in _ok_outcomes
                    )
                    if not card_confirmed:
                        remaining_cards.append({
                            "cardId": t_cid,
                            "attempt": t_att,
                            "dispatchId": t_did,
                            "readbackState": g_state or "pending",
                            "readbackRev": int((g_row or {}).get("readbackRev") or 0),
                        })
                else:
                    # Executed non-passed card (e.g. partial-allowed run): must be explicitly confirmed_not_applied before accepting whole run!
                    card_accounted = (
                        g_ok_disp
                        and g_row.get("readbackVerified") is True
                        and g_state == "confirmed_not_applied"
                    )
                    if not card_accounted:
                        remaining_cards.append({
                            "cardId": t_cid,
                            "attempt": t_att,
                            "dispatchId": t_did,
                            "readbackState": g_state or "pending",
                            "readbackRev": int((g_row or {}).get("readbackRev") or 0),
                        })

            if remaining_cards:
                rem_names = ", ".join(c["cardId"] for c in remaining_cards)
                partial_verdict = {
                    "passed": False,
                    "code": "controlled_op_partial_readback",
                    "reasonZh": f"已确认 {eff_cid} 生效；仍有 {len(remaining_cards)} 张卡待确认回读（{rem_names}），整单暂未验收",
                    "artifactType": "controlled_op",
                    "verifiedAt": now,
                    "missingCapabilities": [],
                    "checks": [{"kind": "readback_confirmed", "ok": True, "cardId": eff_cid, "attempt": eff_att, "dispatchId": latest_did}],
                    "preview": (accept_verdict or {}).get("preview"),
                }
                return {
                    "taskRef": row["task_ref"],
                    "projectId": row["project_id"],
                    "artifactType": "controlled_op",
                    "readbackRecorded": True,
                    "idempotentReplay": idempotent_replay,
                    "accepted": False,
                    "readback": grant_obj,
                    "remainingCards": remaining_cards,
                    "verdict": partial_verdict,
                    "run": self._project_run_detail_conn(conn, row["task_ref"]),
                }

            # All executed cards verified on their current attempts -> accept the whole run atomically!
            final_verdict = dict(accept_verdict or {
                "passed": True,
                "code": "accepted",
                "reasonZh": "受控操作全部卡片已回读确认并通过验收",
                "artifactType": "controlled_op",
                "verifiedAt": now,
                "missingCapabilities": [],
                "checks": [{"kind": "readback_confirmed", "ok": True, "outcome": norm_outcome, "readbackState": "confirmed"}],
                "preview": None,
            })
            stored_verdict = {**final_verdict, "readbackGrants": grants, "lastReadback": grant_obj}
            conn.execute(
                "UPDATE runs SET status = 'accepted', acceptance_evidence_json = ?, updated_at = ? WHERE run_id = ?",
                (_json_dumps(stored_verdict), now, row["run_id"]),
            )
            self._append_event(
                conn, pending,
                kind="artifact_accepted",
                project_id=row["project_id"],
                task_ref=row["task_ref"],
                sender_role="system",
                text=final_verdict["reasonZh"],
                meta={"artifactType": "controlled_op", "code": final_verdict["code"], "status": "accepted"},
            )
            self._settle_unreachable_queued_mentions_conn(
                conn, pending, row["run_id"], row["task_ref"], now=now, reason_override="task_accepted", force_all=True,
            )
            return {
                "taskRef": row["task_ref"],
                "projectId": row["project_id"],
                "artifactType": "controlled_op",
                "readbackRecorded": True,
                "idempotentReplay": idempotent_replay,
                "accepted": True,
                "readback": grant_obj,
                "remainingCards": [],
                "verdict": final_verdict,
                "run": self._project_run_detail_conn(conn, row["task_ref"]),
            }

    def _verify_expected_dispatches_conn(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        expected_dispatches: dict[str, tuple[int, str]],
    ) -> None:
        """Fail closed unless every card is still passed at the exact non-salvaged dispatch generation."""
        from .store import StoreError, _json_loads
        if str(row["approval_mode"] or "") != "turbo":
            raise StoreError(
                "approval_mode_changed_for_acceptance",
                "任务审批策略已变更，已中止自动验收",
                status=409,
            )
        pend_decs, _ = self._decisions_state_conn(conn, row)
        if pend_decs:
            raise StoreError(
                "pending_decisions_unresolved",
                f"尚有 {len(pend_decs)} 项待拍板决定未确认，无法完成最终验收",
                status=409,
                details={"pendingDecisionIds": [d["decisionId"] for d in pend_decs]},
            )
        if not expected_dispatches:
            raise StoreError("stale_dispatch_for_acceptance", "缺少逐卡派发代际校验信息，已中止自动验收", status=409)
        task_rows = conn.execute(
            "SELECT card_id, status, attempt, delivery_json FROM tasks WHERE run_id = ?",
            (row["run_id"],),
        ).fetchall()
        by_cid = {str(t["card_id"]): t for t in task_rows}
        if not by_cid or set(by_cid.keys()) != set(expected_dispatches.keys()):
            raise StoreError(
                "stale_dispatch_for_acceptance",
                "任务卡片集合已变更，已中止自动验收",
                status=409,
            )
        for cid, (exp_attempt_raw, exp_did_raw) in expected_dispatches.items():
            try:
                exp_attempt = int(exp_attempt_raw)
            except (TypeError, ValueError):
                raise StoreError("stale_dispatch_for_acceptance", f"卡片 {cid} 派发轮次无效", status=409)
            exp_did = str(exp_did_raw or "").strip()
            if exp_attempt <= 0 or not exp_did:
                raise StoreError("stale_dispatch_for_acceptance", f"卡片 {cid} 缺少派发代际标识", status=409)
            t = by_cid[cid]
            if str(t["status"]) != "passed" or int(t["attempt"] or 0) != exp_attempt:
                raise StoreError(
                    "stale_dispatch_for_acceptance",
                    f"卡片 {cid} 状态或轮次已变更，已中止自动验收",
                    status=409,
                )
            delivery_obj = _json_loads(t["delivery_json"], {})
            if isinstance(delivery_obj, dict) and delivery_obj.get("salvaged") is True:
                raise StoreError(
                    "salvaged_delivery_requires_manual_acceptance",
                    f"卡片 {cid} 为兜底回收产物，需人工确认验收",
                    status=409,
                )
            latest_disp = conn.execute(
                "SELECT dispatch_id, attempt, status, stats_json FROM dispatches "
                "WHERE run_id = ? AND card_id = ? ORDER BY attempt DESC, rowid DESC LIMIT 1",
                (row["run_id"], cid),
            ).fetchone()
            if (
                not latest_disp
                or str(latest_disp["dispatch_id"]) != exp_did
                or int(latest_disp["attempt"] or 0) != exp_attempt
                or str(latest_disp["status"]) != "passed"
            ):
                raise StoreError(
                    "stale_dispatch_for_acceptance",
                    f"卡片 {cid} 最新派发代际不匹配，已中止自动验收",
                    status=409,
                )
            stats_obj = _json_loads(latest_disp["stats_json"], {})
            if isinstance(stats_obj, dict) and stats_obj.get("salvaged") is True:
                raise StoreError(
                    "salvaged_delivery_requires_manual_acceptance",
                    f"卡片 {cid} 派发统计标记为兜底回收，需人工确认验收",
                    status=409,
                )

    def record_artifact_acceptance(
        self,
        task_ref: str,
        *,
        project_id: str = "",
        evidence: dict[str, Any],
        workspace: Path | None = None,
        declared_capabilities: dict[str, Any] | set[str] | list[str] | None = None,
        expected_dispatches: dict[str, tuple[int, str]] | None = None,
    ) -> dict[str, Any]:
        """Evaluate & record non-code artifact acceptance outside SQLite write lock, strictly serialized per task."""
        from .store import StoreError, _json_dumps, _json_loads, evaluate_artifact_acceptance, utcnow
        resolved_ref = self._resolve_task_ref_unlocked(task_ref)
        if not resolved_ref:
            raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
        with self._get_accept_lock(resolved_ref):
            # P0-1 & P1-1: ALL controlled_op acceptance & readback registration go through the unified
            # per-card identity + status + optimistic readbackRev path!
            ev_dict = evidence if isinstance(evidence, dict) else {}
            raw_rb_in = str(ev_dict.get("readbackState") or ev_dict.get("readback_state") or "").strip().lower()
            rb_state_in = "confirmed" if raw_rb_in == "confirmed_applied" else raw_rb_in
            rb_verified_in = ev_dict.get("readbackVerified") is True or ev_dict.get("readback_verified") is True
            exp_rb_rev = (
                ev_dict.get("expectedReadbackRev")
                if "expectedReadbackRev" in ev_dict
                else ev_dict.get("expected_readback_rev")
            )
            with self._read() as conn:
                row_chk = self._resolve_run_row(conn, resolved_ref)
                is_ctrl_op = bool(
                    row_chk
                    and normalize_artifact_type(row_chk["artifact_type"] if "artifact_type" in row_chk.keys() else "code")
                    == "controlled_op"
                )
                ctrl_aspec = _json_loads(row_chk["artifact_spec_json"], {}) if (row_chk and "artifact_spec_json" in row_chk.keys()) else {}
            if is_ctrl_op:
                if rb_state_in == "confirmed_not_applied" and rb_verified_in:
                    rb_res = self._record_controlled_op_readback_locked(
                        resolved_ref,
                        task_ref_raw=task_ref,
                        project_id=project_id,
                        card_id=str(ev_dict.get("cardId") or ev_dict.get("card_id") or ""),
                        attempt=ev_dict.get("attempt"),
                        dispatch_id=str(ev_dict.get("dispatchId") or ev_dict.get("dispatch_id") or ""),
                        readback_verified=True,
                        rb_state="confirmed_not_applied",
                        readback_summary=str(ev_dict.get("readbackSummary") or ev_dict.get("summary") or ""),
                        expected_readback_rev=exp_rb_rev,
                        try_finalize_accept=False,
                        now=utcnow(),
                    )
                    verdict_rb = {
                        "passed": False,
                        "code": "readback_confirmed_not_applied",
                        "reasonZh": "已登记回读确认（外部操作未生效），现允许对该卡执行一次显式人工重试",
                        "artifactType": "controlled_op",
                        "verifiedAt": utcnow(),
                        "readbackState": "confirmed_not_applied",
                        "readback": rb_res["readback"],
                        "missingCapabilities": [],
                        "checks": [{"kind": "readback_confirmed_not_applied", "ok": True, "cardId": rb_res["readback"]["cardId"], "attempt": rb_res["readback"]["attempt"], "dispatchId": rb_res["readback"]["dispatchId"]}],
                        "preview": None,
                    }
                    return {
                        "taskRef": rb_res["taskRef"],
                        "projectId": rb_res["projectId"],
                        "artifactType": "controlled_op",
                        "readbackRecorded": True,
                        "idempotentReplay": rb_res.get("idempotentReplay", False),
                        "accepted": False,
                        "readback": rb_res["readback"],
                        "verdict": verdict_rb,
                        "run": rb_res["run"],
                    }

                # Positive controlled_op acceptance: validate evidence structure first, then run unified per-card identity & version check!
                verdict_ctrl = evaluate_artifact_acceptance(
                    "controlled_op",
                    spec=ctrl_aspec if isinstance(ctrl_aspec, dict) else {},
                    evidence=ev_dict,
                    workspace=workspace,
                    declared_capabilities=declared_capabilities,
                )
                if verdict_ctrl["passed"]:
                    return self._record_controlled_op_readback_locked(
                        resolved_ref,
                        task_ref_raw=task_ref,
                        project_id=project_id,
                        card_id=str(ev_dict.get("cardId") or ev_dict.get("card_id") or ""),
                        attempt=ev_dict.get("attempt"),
                        dispatch_id=str(ev_dict.get("dispatchId") or ev_dict.get("dispatch_id") or ""),
                        readback_verified=True,
                        rb_state="confirmed",
                        readback_summary=str(ev_dict.get("readbackSummary") or ev_dict.get("summary") or ""),
                        expected_readback_rev=exp_rb_rev,
                        outcome=str(ev_dict.get("outcome") or ""),
                        try_finalize_accept=True,
                        accept_verdict=verdict_ctrl,
                        now=utcnow(),
                    )

            # Phase 1 (read-only): validate state, project, artifact_type, and load spec/workspace
            with self._read() as conn:
                row = self._resolve_run_row(conn, resolved_ref)
                if not row:
                    raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
                if project_id and str(row["project_id"]) != str(project_id):
                    raise StoreError("project_mismatch", "任务不属于指定项目", status=403)
                atype = normalize_artifact_type(row["artifact_type"] if "artifact_type" in row.keys() else "code")
                if atype == "code":
                    raise StoreError(
                        "code_acceptance_via_verify_and_merge",
                        "代码任务必须走独立工作树验证与合入验收路径",
                        status=409,
                    )
                if row["archived"] or row["status"] != "ready_to_accept":
                    raise StoreError(
                        "invalid_task_state_for_acceptance",
                        f"当前任务状态 ({row['status']}) 不可执行产物验收，仅 ready_to_accept 且未归档任务可验收",
                        status=409,
                    )
                if expected_dispatches is not None:
                    self._verify_expected_dispatches_conn(conn, row, expected_dispatches)
                pend_decs, _ = self._decisions_state_conn(conn, row)
                if pend_decs:
                    raise StoreError(
                        "pending_decisions_unresolved",
                        f"尚有 {len(pend_decs)} 项待拍板决定未确认，无法完成最终验收",
                        status=409,
                        details={"pendingDecisionIds": [d["decisionId"] for d in pend_decs]},
                    )
                aspec = _json_loads(row["artifact_spec_json"], {}) if "artifact_spec_json" in row.keys() else {}
                ws_path = workspace
                if ws_path is None:
                    proj = conn.execute("SELECT workspace_path FROM projects WHERE project_id = ?", (row["project_id"],)).fetchone()
                    if proj and proj["workspace_path"]:
                        ws_path = Path(proj["workspace_path"])

            # Phase 2 (no DB lock held!): run streaming file/artifact inspection
            verdict = evaluate_artifact_acceptance(
                atype,
                spec=aspec if isinstance(aspec, dict) else {},
                evidence=evidence if isinstance(evidence, dict) else {},
                workspace=ws_path,
                declared_capabilities=declared_capabilities,
            )

            # Phase 3 (atomic write tx): re-verify status & persist verdict
            now = utcnow()
            with self._tx() as (conn, pending):
                row = self._resolve_run_row(conn, resolved_ref)
                if not row:
                    raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
                if row["archived"] or row["status"] != "ready_to_accept":
                    raise StoreError(
                        "invalid_task_state_for_acceptance",
                        f"任务状态已变更 ({row['status']})，已中止验收写入",
                        status=409,
                    )
                if expected_dispatches is not None:
                    self._verify_expected_dispatches_conn(conn, row, expected_dispatches)
                # Preserve any existing readbackGrants alongside latest acceptance verdict
                prev_acc = _json_loads(row["acceptance_evidence_json"], {}) if "acceptance_evidence_json" in row.keys() else {}
                stored_verdict = dict(verdict)
                if isinstance(prev_acc, dict) and isinstance(prev_acc.get("readbackGrants"), dict):
                    stored_verdict["readbackGrants"] = prev_acc["readbackGrants"]
                conn.execute(
                    "UPDATE runs SET acceptance_evidence_json = ?, updated_at = ? WHERE run_id = ?",
                    (_json_dumps(stored_verdict), now, row["run_id"]),
                )
                if verdict["passed"]:
                    conn.execute(
                        "UPDATE runs SET status = 'accepted', updated_at = ? WHERE run_id = ?",
                        (now, row["run_id"]),
                    )
                    self._append_event(
                        conn, pending,
                        kind="artifact_accepted",
                        project_id=row["project_id"],
                        task_ref=row["task_ref"],
                        sender_role="system",
                        text=verdict["reasonZh"],
                        meta={
                            "artifactType": atype, "code": verdict["code"], "status": "accepted",
                            "approvalMode": str(row["approval_mode"] or ""),
                            "autoAccepted": str(row["approval_mode"] or "") == "turbo",
                        },
                    )
                    self._settle_unreachable_queued_mentions_conn(
                        conn, pending, row["run_id"], row["task_ref"], now=now, reason_override="task_accepted", force_all=True,
                    )
                else:
                    self._append_event(
                        conn, pending,
                        kind="artifact_acceptance_blocked",
                        project_id=row["project_id"],
                        task_ref=row["task_ref"],
                        sender_role="system",
                        text=verdict["reasonZh"],
                        meta={"artifactType": atype, "code": verdict["code"], "missingCapabilities": verdict.get("missingCapabilities", [])},
                    )
                return {
                    "taskRef": row["task_ref"],
                    "projectId": row["project_id"],
                    "artifactType": atype,
                    "verdict": verdict,
                    "run": self._project_run_detail_conn(conn, row["task_ref"]),
                }

    def record_admin_approval(
        self,
        *,
        request_id: str,
        kind: str,
        title: str,
        summary: str = "",
        outcome: str = "approved",
        payload: dict[str, Any] | None = None,
    ) -> None:
        from .store import _json_dumps, utcnow
        now = utcnow()
        with self._tx() as (conn, _):
            conn.execute(
                "INSERT OR REPLACE INTO approvals(request_id, task_ref, project_id, kind, title, outcome, summary, payload_json, created_at, decided_at) "
                "VALUES (?, '', '', ?, ?, ?, ?, ?, ?, ?)",
                (request_id, kind, title[:160], outcome, summary[:400], _json_dumps(payload or {}), now, now),
            )

    def list_approvals(self, *, limit: int = 30, outcome: str = "all", project_id: str = "", task_ref: str = "") -> list[dict[str, Any]]:
        from .store import _iso_to_epoch_sec
        with self._read() as conn:
            clauses = ["1=1"]
            params: list[Any] = []
            if outcome and outcome != "all":
                clauses.append("outcome = ?")
                params.append(outcome)
            if project_id:
                clauses.append("project_id = ?")
                params.append(project_id)
            if task_ref:
                clauses.append("(task_ref = ? OR request_id = ?)")
                params.extend([task_ref, task_ref])
            params.append(max(1, min(50, int(limit))))
            rows = conn.execute(
                f"SELECT * FROM approvals WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            kind_labels = {"dispatch": "开工审批", "final_accept": "终验合入", "policy": "策略变更"}
            out_labels = {"queued": "待确认", "approved": "已通过", "used": "已使用", "rejected": "已拒绝", "expired": "已过期", "cancelled": "已取消"}
            return [
                {
                    "request_id": r["request_id"],
                    "requestId": r["request_id"],
                    "id": r["request_id"],
                    "taskRef": r["task_ref"],
                    "projectId": r["project_id"],
                    "title": r["title"],
                    "kind": r["kind"],
                    "kind_label": kind_labels.get(r["kind"], r["kind"]),
                    "outcome": r["outcome"],
                    "outcome_label": out_labels.get(r["outcome"], r["outcome"]),
                    "decided_at": _iso_to_epoch_sec(r["decided_at"] or r["created_at"]),
                    "decidedAt": r["decided_at"] or r["created_at"],
                    "summary": r["summary"],
                }
                for r in rows
            ]
