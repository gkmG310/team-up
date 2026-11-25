"""Unified MCP synthetic acceptance: four branches, auth denials, Q&A, wake/board, readback."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CAND = HERE.parent
sys.path.insert(0, str(CAND / "src"))
sys.path.insert(0, str(HERE))

from mcp_client import McpClient, start_if_possible  # noqa: E402
from setup_case import confirm_attempt_stop  # noqa: E402
from trisession.adapters import build_registry  # noqa: E402
from trisession.core import Service  # noqa: E402

TOOLS_EXPECTED = [
    "trisession_list_tasks", "trisession_claim_task", "trisession_submit_result",
    "trisession_send_message", "trisession_read_inbox",
]
FAILURES: list[str] = []
CASES: list[dict] = []
CALLS: list[dict] = []


def check(name: str, condition: bool, detail=None) -> None:
    case = {"name": name, "passed": bool(condition), "detail": detail}
    CASES.append(case)
    if not condition:
        FAILURES.append(name)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def observer_files(path: Path) -> list[Path]:
    if "__" in path.name:
        return [path] if path.exists() else []
    return sorted(path.parent.glob(f"*{path.name}"))


def observer_records(path: Path) -> list[dict]:
    records = []
    for file in observer_files(path):
        if not file.exists():
            continue
        records.extend(json.loads(line) for line in
                       file.read_text(encoding="utf-8").splitlines() if line.strip())
    return records


def observe_count(path: Path, endpoint: str | None = None) -> int:
    return sum(1 for item in observer_records(path)
               if item.get("method") == "tools/call"
               and (endpoint is None or item.get("endpoint") == endpoint))


class Call:
    def __init__(self, label: str, client: McpClient, observer: Path):
        self.label = label
        self.client = client
        self.observer = client.observer
        self.before = observe_count(self.observer)
        self.result = None

    def run(self, tool: str, arguments: dict) -> dict:
        self.result = self.client.call(tool, arguments)
        after = observe_count(self.observer)
        CALLS.append({"label": self.label, "endpoint": self.client.endpoint, "tool": tool,
                      "before": self.before, "after": after, "delta": after - self.before,
                      "ok": self.result.get("ok", False),
                      "code": (self.result.get("meta") or {}).get("errorCode")
                      or self.result.get("code")})
        return self.result


def main() -> int:
    work = Path(sys.argv[1]).resolve()
    case = json.loads((work / "case.json").read_text(encoding="utf-8"))
    run_id = os.environ.get("TRISESSION_RUN_ID") or f"unified-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    observer = work / "evidence" / "observer.jsonl"
    observer.parent.mkdir(parents=True, exist_ok=True)
    observer.write_text("", encoding="utf-8")
    task = case["task"]
    auth_task = case["authTask"]
    service = Service(work / "state", build_registry(work / "state", work / "config",
                                                     mode="synthetic"), source="synthetic")

    initial_board = service.board(task)
    check("board initial 4/4", len(initial_board.get("branches", [])) == 4,
          [b.get("role") for b in initial_board.get("branches", [])])
    check("initial external pending/claimable",
          all(b.get("status") == "pending" for b in initial_board["branches"]
              if b.get("role") != "codex"), initial_board["branches"])

    clients = {}
    for endpoint in ("dsh", "kimicode", "kimiwork"):
        client, diag = start_if_possible(CAND, work, endpoint, observer, run_id)
        if client is None:
            check(f"start {endpoint}", False, diag)
            continue
        clients[endpoint] = client
        check(f"tools {endpoint} 5/5", sorted(client.tools) == sorted(TOOLS_EXPECTED), client.tools)

    # Three independent endpoints list/claim/submit their own branches.
    lists = {}
    for endpoint, client in clients.items():
        call = Call(f"{endpoint} list", client, observer)
        lists[endpoint] = call.run("trisession_list_tasks", {})
        check(f"{endpoint} list allowed", lists[endpoint].get("ok") is True,
              lists[endpoint])

    claims = {}
    def claim_one(endpoint: str) -> tuple[str, dict]:
        client = clients[endpoint]
        return endpoint, Call(f"{endpoint} claim", client, observer).run(
            "trisession_claim_task", {"taskId": task})
    with ThreadPoolExecutor(max_workers=3) as pool:
        for endpoint, result in pool.map(claim_one, list(clients)):
            claims[endpoint] = result
            check(f"{endpoint} claim", result.get("ok") is True
                  and result.get("state") == "claimed", result)
    check("three distinct claim receipts", len({r.get("claimReceiptId") for r in claims.values()}) == 3,
          claims)

    replays = {}
    for endpoint, client in clients.items():
        replay = Call(f"{endpoint} claim replay", client, observer).run(
            "trisession_claim_task", {"taskId": task})
        replays[endpoint] = replay
        check(f"{endpoint} claim replay same receipt",
              replay.get("duplicate") is True
              and replay.get("claimReceiptId") == claims[endpoint].get("claimReceiptId"), replay)

    check("board claimed 4/4 cards", len(service.board(task).get("branches", [])) == 4,
          [b.get("role") for b in service.board(task).get("branches", [])])
    board_claimed = service.board(task)
    check("board after claim external running",
          len(board_claimed.get("branches", [])) == 4
          and all(b.get("status") == "running" for b in board_claimed["branches"]
                  if b.get("role") != "codex"), board_claimed["branches"])

    # One cross-branch question/reply; kimiwork must not read it.
    dsh = clients["dsh"]
    kimicode = clients["kimicode"]
    kimiwork = clients["kimiwork"]
    question = Call("dsh question", dsh, observer).run(
        "trisession_send_message", {"taskId": task, "toRole": "kimicode",
                                    "kind": "question", "body": "synthetic question"})
    check("question delivered", question.get("ok") is True, question)
    question_id = (question.get("message") or {}).get("msg_id")
    inbox_k = Call("kimicode inbox", kimicode, observer).run(
        "trisession_read_inbox", {"taskId": task})
    check("kimicode sees question", any(m["msgId"] == question_id
                                        for m in inbox_k.get("messages", [])), inbox_k)
    inbox_w = Call("kimiwork inbox", kimiwork, observer).run(
        "trisession_read_inbox", {"taskId": task})
    check("kimiwork cannot read question", all(m["msgId"] != question_id
                                               for m in inbox_w.get("messages", [])), inbox_w)
    answer = Call("kimicode answer", kimicode, observer).run(
        "trisession_send_message", {"taskId": task, "toRole": "dsh",
                                    "kind": "answer", "body": "synthetic answer",
                                    "replyTo": question_id})
    answer_refs = str((answer.get("message") or {}).get("refs") or "")
    check("answer delivered and linked", answer.get("ok") is True
          and f"reply-to:{question_id}" in answer_refs, answer)
    inbox_d = Call("dsh inbox", dsh, observer).run("trisession_read_inbox", {"taskId": task})
    check("dsh sees answer", any(m["msgId"] == (answer.get("message") or {}).get("msg_id")
                                 for m in inbox_d.get("messages", [])), inbox_d)
    # Replays must not add rows.
    before_messages = len(service.store.rows("messages", task_id=task))
    q_replay = Call("dsh question replay", dsh, observer).run(
        "trisession_send_message", {"taskId": task, "toRole": "kimicode",
                                    "kind": "question", "body": "synthetic question"})
    a_replay = Call("kimicode answer replay", kimicode, observer).run(
        "trisession_send_message", {"taskId": task, "toRole": "dsh",
                                    "kind": "answer", "body": "synthetic answer",
                                    "replyTo": question_id})
    after_messages = len(service.store.rows("messages", task_id=task))
    check("question/answer replay no new rows", q_replay.get("duplicate") is True
          and a_replay.get("duplicate") is True and before_messages == after_messages,
          {"before": before_messages, "after": after_messages, "q": q_replay, "a": a_replay})

    # Each external submits its own artifact; replay is the same receipt.
    message_refs = {"kimicode": [question_id], "dsh": [answer["message"]["msg_id"]]}
    submits = {}
    for endpoint, client in clients.items():
        artifact = Path(case["artifacts"]) / f"{endpoint}.md"
        digest = sha256(artifact)
        result = Call(f"{endpoint} submit", client, observer).run(
            "trisession_submit_result", {
                "taskId": task, "claimReceiptId": claims[endpoint]["claimReceiptId"],
                "summary": f"{endpoint} synthetic result",
                "assertions": [{"name": "synthetic", "passed": True}],
                "evidence": [{"path": str(artifact), "sha256": digest}],
                "artifacts": [{"id": f"{endpoint}.md", "name": f"{endpoint}.md",
                               "path": str(artifact), "sha256": digest}],
                "messageRefs": message_refs.get(endpoint, []), "runNo": 1})
        submits[endpoint] = result
        check(f"{endpoint} submit accepted", result.get("state") == "accepted", result)
        replay = Call(f"{endpoint} submit replay", client, observer).run(
            "trisession_submit_result", {
                "taskId": task, "claimReceiptId": claims[endpoint]["claimReceiptId"],
                "summary": f"{endpoint} synthetic result",
                "assertions": [{"name": "synthetic", "passed": True}],
                "evidence": [{"path": str(artifact), "sha256": digest}],
                "artifacts": [{"id": f"{endpoint}.md", "name": f"{endpoint}.md",
                               "path": str(artifact), "sha256": digest}],
                "messageRefs": message_refs.get(endpoint, []), "runNo": 1})
        check(f"{endpoint} submit replay same receipt",
              replay.get("receiptId") == result.get("receiptId"), replay)

    check("board submitted 4/4 cards", len(service.board(task).get("branches", [])) == 4,
          [b.get("role") for b in service.board(task).get("branches", [])])
    board_submitted = service.board(task)
    check("board after submit external handed_back",
          len(board_submitted.get("branches", [])) == 4
          and all(b.get("status") == "handed_back" for b in board_submitted["branches"]
                  if b.get("role") != "codex"), board_submitted["branches"])

    for client in clients.values():
        client.close()

    # Codex reviews each external branch and performs exactly one final acceptance.
    review_ids = {}
    for endpoint in clients:
        branch = service.branch(task, endpoint)
        handback = service._latest_receipt(task, endpoint, "handback", "accepted")
        check(f"{endpoint} one accepted handback", handback is not None
              and len(service.store.rows("receipts", task_id=task, role=endpoint,
                                         kind="handback", state="accepted")) == 1,
              {"branch": branch["status"], "handback": handback and handback["receipt_id"]})
        review = service.review(task_id=task, role=endpoint, decision="accept",
                                attempt_no=1, handback_id=handback["receipt_id"],
                                note="synthetic Codex review", actor="codex")
        review_ids[endpoint] = review["receipt"]["receipt_id"]
        check(f"{endpoint} review accepted", review["receipt"]["state"] == "accepted", review)

    accepted = service.accept_task(task_id=task, note="synthetic final acceptance", actor="codex")
    check("Codex final acceptance once", accepted.get("applied") is True
          and service.task(task)["acceptance_state"] == "accepted", accepted)
    accepted_again = service.accept_task(task_id=task, note="synthetic final acceptance",
                                         actor="codex")
    check("final acceptance replay duplicate", accepted_again.get("duplicate") is True,
          accepted_again)
    check("board accepted 4/4 cards", len(service.board(task).get("branches", [])) == 4,
          [b.get("role") for b in service.board(task).get("branches", [])])
    board_done = service.board(task)
    check("board after acceptance 4/4 reviewed",
          len(board_done.get("branches", [])) == 4
          and all(b.get("review") == "accepted" for b in board_done["branches"]),
          board_done["branches"])

    # Six auth denial cases: five coordinator rejections + one startup rejection.
    auth_reports = []
    auth_roles = ["auth_unverified", "auth_expired", "auth_wrong", "auth_nontarget",
                  "auth_revoked", "auth_missing"]
    expected_codes = {
        "auth_unverified": "mcp_binding_unverified",
        "auth_expired": "mcp_binding_expired",
        "auth_wrong": "mcp_host_mismatch",
        "auth_nontarget": "mcp_branch_missing",
        "auth_revoked": "mcp_binding_revoked",
        "auth_missing": "endpoint_unknown",
    }
    auth_observer_before = observe_count(observer)
    for role in auth_roles:
        client, diag = start_if_possible(CAND, work, role, observer, run_id)
        claim_result = submit_result = None
        adapter_rejected = client is None
        if client is not None:
            claim_result = Call(f"{role} claim", client, observer).run(
                "trisession_claim_task", {"taskId": auth_task})
            submit_result = Call(f"{role} submit", client, observer).run(
                "trisession_submit_result", {
                    "taskId": auth_task, "claimReceiptId": "CLM-NONE",
                    "summary": "must be denied", "artifacts": []})
            client.close()
        if adapter_rejected:
            claim_result = {"ok": False, "adapter": True,
                            "meta": {"errorCode": "endpoint_unknown"}, "detail": diag}
            submit_result = dict(claim_result)
        got_codes = {(claim_result or {}).get("meta", {}).get("errorCode"),
                     (submit_result or {}).get("meta", {}).get("errorCode")}
        auth_reports.append({"role": role, "start": diag, "claim": claim_result,
                             "submit": submit_result, "adapterRejected": adapter_rejected,
                             "codes": sorted(c for c in got_codes if c)})
        check(f"{role} claim denied", claim_result.get("ok") is False, claim_result)
        check(f"{role} submit denied", submit_result.get("ok") is False, submit_result)
        expected = expected_codes[role]
        check(f"{role} expected error", expected in got_codes, sorted(got_codes))
    auth_observer_after = observe_count(observer)
    coordinator_received = auth_observer_after - auth_observer_before
    check("auth rejections received 10, no writes", coordinator_received == 10,
          {"before": auth_observer_before, "after": auth_observer_after})
    check("6x2 denials", len(auth_reports) == 6
          and all(not r["claim"].get("ok") and not r["submit"].get("ok")
                  for r in auth_reports), auth_reports)

    # Wake state and board are recorded; no auto wake call exists.
    wake = service.wake_status(task)
    check("wake states: codex not_required, three blocked",
          [b for b in wake["branches"] if b["state"] == "not_required"] ==
          [b for b in wake["branches"] if b["role"] == "codex"]
          and sum(1 for b in wake["branches"] if b["state"] == "blocked") == 3,
          wake)
    check("no auto wake attempts", all(b["attempts"] == 0 for b in wake["branches"]), wake)
    for role in auth_roles:
        service.set_wake_state(task_id=auth_task, role=role, state="pending",
                               detail="synthetic pending", actor="codex")
    pending = service.wake_status(auth_task)
    check("wake pending recorded", sum(1 for b in pending["branches"]
                                       if b["state"] == "pending") == 6, pending)
    for role in auth_roles:
        service.set_wake_state(task_id=auth_task, role=role, state="started",
                               detail="synthetic started", actor="codex")
    started = service.wake_status(auth_task)
    check("wake started recorded", sum(1 for b in started["branches"]
                                       if b["state"] == "started") == 6, started)
    for role in auth_roles:
        service.set_wake_state(task_id=auth_task, role=role, state="blocked",
                               detail="synthetic blocked", actor="codex")
    paused_board = service.board(case["pausedTask"])
    check("paused board contrast", len(paused_board.get("branches", [])) == 2
          and any(b.get("role") == "dsh" and b.get("status") == "blocked"
                  for b in paused_board.get("branches", [])), paused_board)

    # Close the service and read the ledger independently, read-only.
    readback = read_ledger(work, case, run_id)
    check("readback ok", readback["ok"] is True, readback)
    # 终验后通过公开 stop_confirm 释放 four_task 的外部写锁，使后续同工作区 six_task 可合法领取
    for _role in ("dsh", "kimicode", "kimiwork"):
        confirm_attempt_stop(service, task, _role, 1)

    host_caps = {}
    for host in ("dsh", "kimicode", "kimiwork"):
        caps = json.loads((CAND / "hosts" / host / "capabilities.json").read_text(encoding="utf-8"))
        host_caps[host] = caps
        check(f"{host} wake blocked", caps.get("wake", {}).get("state") == "blocked", caps)
        check(f"{host} capability no auto wake", caps.get("wake", {}).get("autoCalls", 0) == 0, caps)
    manifest_names = [t["name"] for t in json.loads(
        (CAND / "mcp" / "tools.json").read_text(encoding="utf-8"))["tools"]]
    check("one tool manifest 5/5", manifest_names == TOOLS_EXPECTED, manifest_names)

    report = {
        "ok": not FAILURES,
        "hostCapabilities": host_caps,
        "toolManifest": {"path": str(CAND / "mcp" / "tools.json"), "tools": manifest_names},
        "runId": run_id,
        "candidate": str(CAND),
        "work": str(work),
        "caseCount": len(CASES),
        "failures": FAILURES,
        "cases": CASES,
        "calls": CALLS,
        "claims": claims,
        "submits": submits,
        "reviews": review_ids,
        "auth": auth_reports,
        "wake": wake,
        "board": {"initial": initial_board, "claimed": board_claimed,
                  "submitted": board_submitted, "accepted": board_done,
                  "paused": paused_board},
        "observer": {"business": observe_count(observer),
                     "byEndpoint": {endpoint: observe_count(observer, endpoint)
                                    for endpoint in ("dsh", "kimicode", "kimiwork",
                                                     *auth_roles)},
                     "protocol": {"initialize": sum(1 for r in observer_records(observer)
                                                    if r.get("method") == "initialize"),
                                  "tools/list": sum(1 for r in observer_records(observer)
                                                    if r.get("method") == "tools/list")}},
        "readback": readback,
    }
    evidence = work / "evidence"
    (evidence / "acceptance-result.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (evidence / "observer.jsonl").replace(evidence / "observer-e2e.jsonl") \
        if False else None
    print(json.dumps({k: report[k] for k in ("ok", "runId", "caseCount", "failures",
                                             "observer", "readback")},
                     ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def read_ledger(work: Path, case: dict, run_id: str) -> dict:
    db = work / "state" / "synthetic" / "hub.sqlite3"
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    out: dict = {"ok": False, "runId": run_id, "main": {}, "auth": {}, "messages": {}}
    try:
        task = case["task"]
        external = ("dsh", "kimicode", "kimiwork")
        for role in (*external, "codex"):
            attempts = [dict(r) for r in conn.execute(
                "SELECT * FROM attempts WHERE task_id=? AND role=? ORDER BY attempt_no",
                (task, role))]
            claims = [dict(r) for r in conn.execute(
                "SELECT * FROM receipts WHERE task_id=? AND role=? AND kind='claim' "
                "AND state='accepted'", (task, role))]
            handbacks = [dict(r) for r in conn.execute(
                "SELECT * FROM receipts WHERE task_id=? AND role=? AND kind='handback' "
                "AND state='accepted'", (task, role))]
            reviews = [dict(r) for r in conn.execute(
                "SELECT * FROM receipts WHERE task_id=? AND role=? AND kind='review' "
                "AND state='accepted'", (task, role))]
            branch = dict(conn.execute(
                "SELECT * FROM branches WHERE task_id=? AND role=?", (task, role)).fetchone())
            artifact = handbacks[0].get("artifacts_json") if handbacks else ""
            actual = sha256(Path(json.loads(artifact)[0]["path"])) if artifact else ""
            registered = json.loads(artifact)[0]["sha256"].upper() if artifact else ""
            out["main"][role] = {
                "attempts": len(attempts), "attemptState": attempts[0]["state"] if attempts else None,
                "writeState": attempts[0]["write_state"] if attempts else None,
                "claimReceipts": len(claims), "claimReceiptId": claims[0]["receipt_id"] if claims else None,
                "acceptedHandbacks": len(handbacks),
                "handbackReceiptId": handbacks[0]["receipt_id"] if handbacks else None,
                "reviews": len(reviews), "branchStatus": branch["status"],
                "reviewState": branch["review_state"],
                "registeredArtifactSha256": registered, "actualArtifactSha256": actual,
            }
        task_row = dict(conn.execute("SELECT * FROM tasks WHERE task_id=?", (task,)).fetchone())
        out["main"]["taskStatus"] = task_row["status"]
        out["main"]["acceptanceState"] = task_row["acceptance_state"]
        out["publishEvents"] = conn.execute(
            "SELECT count(*) FROM events WHERE type='task.created' AND task_id=?", (task,)).fetchone()[0]
        out["acceptEvents"] = conn.execute(
            "SELECT count(*) FROM events WHERE type='task.accepted' AND task_id=?", (task,)).fetchone()[0]
        auth_attempts = 0
        auth_claims = 0
        auth_handbacks = 0
        for role in case["authEndpoints"]:
            auth_attempts += conn.execute(
                "SELECT count(*) FROM attempts WHERE task_id=? AND role=?",
                (case["authTask"], role)).fetchone()[0]
            auth_claims += conn.execute(
                "SELECT count(*) FROM receipts WHERE task_id=? AND role=? AND kind='claim'",
                (case["authTask"], role)).fetchone()[0]
            auth_handbacks += conn.execute(
                "SELECT count(*) FROM receipts WHERE task_id=? AND role=? AND kind='handback'",
                (case["authTask"], role)).fetchone()[0]
        out["auth"] = {"attempts": auth_attempts, "claims": auth_claims,
                       "handbacks": auth_handbacks}
        messages = [dict(r) for r in conn.execute(
            "SELECT msg_id, task_id, from_role, to_role, kind, refs, state FROM messages "
            "WHERE task_id=? ORDER BY created_at", (task,))]
        out["messages"] = {"count": len(messages), "messages": messages,
                           "question": sum(1 for m in messages if m["kind"] == "question"),
                           "answer": sum(1 for m in messages if m["kind"] == "answer")}
        paused = dict(conn.execute("SELECT * FROM attempts WHERE task_id=? AND role='dsh'",
                                   (case["pausedTask"],)).fetchone())
        out["paused"] = {"state": paused["state"], "stopState": paused["stop_state"],
                         "writeState": paused["write_state"]}
        checks = {
            "all_external_one_attempt": all(out["main"][r]["attempts"] == 1 for r in external),
            "all_external_one_claim": all(out["main"][r]["claimReceipts"] == 1 for r in external),
            "all_external_one_handback": all(out["main"][r]["acceptedHandbacks"] == 1 for r in external),
            "all_external_reviewed": all(out["main"][r]["reviews"] == 1 for r in external),
            "artifacts_match": all(out["main"][r]["registeredArtifactSha256"]
                                   == out["main"][r]["actualArtifactSha256"]
                                   and out["main"][r]["actualArtifactSha256"] for r in external),
            "task_accepted": out["main"]["taskStatus"] == "accepted"
                             and out["main"]["acceptanceState"] == "accepted",
            "auth_zero": out["auth"] == {"attempts": 0, "claims": 0, "handbacks": 0},
            "messages_two": out["messages"]["count"] == 2
                            and out["messages"]["question"] == 1
                            and out["messages"]["answer"] == 1,
            "paused_stop_unknown": out["paused"]["stopState"] == "unconfirmed"
                                   and out["paused"]["writeState"] == "writing",
            "publish_once": out["publishEvents"] == 1,
            "accept_once": out["acceptEvents"] == 1,
        }
        out["checks"] = checks
        out["ok"] = all(checks.values())
    finally:
        conn.close()
    return out


if __name__ == "__main__":
    raise SystemExit(main())
