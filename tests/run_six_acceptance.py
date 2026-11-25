"""Six-branch and OpenCode/ZCode additional synthetic acceptance."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CAND = HERE.parent
sys.path.insert(0, str(CAND / "src"))
sys.path.insert(0, str(HERE))

from mcp_client import McpClient, start_if_possible  # noqa: E402
from trisession.adapters import build_registry  # noqa: E402
from trisession.core import Service  # noqa: E402

TOOLS = ["trisession_list_tasks", "trisession_claim_task", "trisession_submit_result",
         "trisession_send_message", "trisession_read_inbox"]
EXTERNAL = ["dsh", "kimicode", "kimiwork", "opencode", "zcode"]
FAILURES: list[str] = []
CASES: list[dict] = []
CALLS: list[dict] = []


def check(name, condition, detail=None):
    CASES.append({"name": name, "passed": bool(condition), "detail": detail})
    if not condition:
        FAILURES.append(name)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def obs_files(path: Path) -> list[Path]:
    if "__" in path.name:
        return [path] if path.exists() else []
    return sorted(path.parent.glob(f"*{path.name}"))


def obs_records(path: Path) -> list[dict]:
    out = []
    for file in obs_files(path):
        if file.exists():
            out.extend(json.loads(line) for line in
                       file.read_text(encoding="utf-8").splitlines() if line.strip())
    return out


def obs_count(path: Path, endpoint: str | None = None) -> int:
    return sum(1 for r in obs_records(path) if r.get("method") == "tools/call"
               and (endpoint is None or r.get("endpoint") == endpoint))


class Call:
    def __init__(self, label, client, observer):
        self.label = label
        self.client = client
        self.observer = client.observer
        self.before = obs_count(self.observer)

    def run(self, tool, arguments):
        result = self.client.call(tool, arguments)
        after = obs_count(self.observer)
        CALLS.append({"label": self.label, "endpoint": self.client.endpoint, "tool": tool,
                      "before": self.before, "after": after, "delta": after - self.before,
                      "ok": result.get("ok", False),
                      "code": (result.get("meta") or {}).get("errorCode") or result.get("code")})
        return result


def main() -> int:
    work = Path(sys.argv[1]).resolve()
    case = json.loads((work / "case.json").read_text(encoding="utf-8"))
    run_id = os.environ.get("TRISESSION_RUN_ID") or \
        f"six-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    observer = work / "evidence" / "six-observer.jsonl"
    observer.parent.mkdir(parents=True, exist_ok=True)
    observer.write_text("", encoding="utf-8")
    task = case["taskSix"]
    service = Service(work / "state", build_registry(work / "state", work / "config",
                                                     mode="synthetic"), source="synthetic")

    initial = service.board(task)
    check("six initial 6/6 cards", len(initial.get("branches", [])) == 6,
          [b.get("role") for b in initial.get("branches", [])])
    check("six initial external pending",
          all(b.get("status") == "pending" for b in initial["branches"]
              if b.get("role") != "codex"), initial["branches"])
    for role in ("opencode", "zcode"):
        card = next(b for b in initial["branches"] if b.get("role") == role)
        check(f"six {role} initial pending/blocked wake",
              card.get("status") == "pending" and card.get("wake_state") == "blocked", card)
    four_board = service.board(case["task"])
    check("four unchanged 4/4 cards", len(four_board.get("branches", [])) == 4,
          [b.get("role") for b in four_board.get("branches", [])])

    clients = {}
    for endpoint in EXTERNAL:
        client, diag = start_if_possible(CAND, work, endpoint, observer, run_id)
        if client is None:
            check(f"six start {endpoint}", False, diag)
            continue
        clients[endpoint] = client
        check(f"six tools {endpoint} 5/5", sorted(client.tools) == sorted(TOOLS), client.tools)
    if len(clients) != len(EXTERNAL):
        return finish(work, run_id, observer, service, case)

    for endpoint, client in clients.items():
        result = Call(f"{endpoint} six list", client, observer).run(
            "trisession_list_tasks", {"taskId": task})
        check(f"six {endpoint} list", result.get("ok") is True, result)

    claims = {}
    def claim(endpoint):
        return endpoint, Call(f"{endpoint} six claim", clients[endpoint], observer).run(
            "trisession_claim_task", {"taskId": task})
    with ThreadPoolExecutor(max_workers=len(clients)) as pool:
        for endpoint, result in pool.map(claim, list(clients)):
            claims[endpoint] = result
            check(f"six {endpoint} claim", result.get("ok") is True, result)
    check("six five distinct receipts", len({c.get("claimReceiptId") for c in claims.values()}) == 5,
          claims)
    for endpoint, client in clients.items():
        replay = Call(f"{endpoint} six claim replay", client, observer).run(
            "trisession_claim_task", {"taskId": task})
        check(f"six {endpoint} claim replay",
              replay.get("duplicate") is True
              and replay.get("claimReceiptId") == claims[endpoint].get("claimReceiptId"), replay)

    board_claimed = service.board(task)
    check("six after claim external running",
          len(board_claimed.get("branches", [])) == 6
          and all(b.get("status") == "running" for b in board_claimed["branches"]
                  if b.get("role") != "codex"), board_claimed["branches"])
    for role in ("opencode", "zcode"):
        card = next(b for b in board_claimed["branches"] if b.get("role") == role)
        check(f"six {role} claimed/started", card.get("status") == "running", card)

    # One OpenCode <-> ZCode question/reply; a third endpoint cannot read it.
    opencode = clients["opencode"]
    zcode = clients["zcode"]
    third = clients["kimiwork"]
    question = Call("opencode -> zcode question", opencode, observer).run(
        "trisession_send_message", {"taskId": task, "toRole": "zcode",
                                    "kind": "question", "body": "six-branch question"})
    check("six question delivered", question.get("ok") is True, question)
    question_id = (question.get("message") or {}).get("msg_id")
    zread = Call("zcode inbox", zcode, observer).run("trisession_read_inbox", {"taskId": task})
    check("zcode sees question", any(m["msgId"] == question_id
                                     for m in zread.get("messages", [])), zread)
    third_read = Call("third inbox", third, observer).run("trisession_read_inbox", {"taskId": task})
    check("third endpoint cannot read question", all(m["msgId"] != question_id
                                                     for m in third_read.get("messages", [])),
          third_read)
    answer = Call("zcode answer", zcode, observer).run(
        "trisession_send_message", {"taskId": task, "toRole": "opencode",
                                    "kind": "answer", "body": "six-branch answer",
                                    "replyTo": question_id})
    check("six answer delivered", answer.get("ok") is True
          and f"reply-to:{question_id}" in str((answer.get("message") or {}).get("refs") or ""),
          answer)
    oread = Call("opencode inbox", opencode, observer).run("trisession_read_inbox", {"taskId": task})
    check("opencode sees answer", any(m["msgId"] == (answer.get("message") or {}).get("msg_id")
                                      for m in oread.get("messages", [])), oread)
    before_messages = len(service.store.rows("messages", task_id=task))
    q_replay = Call("open question replay", opencode, observer).run(
        "trisession_send_message", {"taskId": task, "toRole": "zcode",
                                    "kind": "question", "body": "six-branch question"})
    a_replay = Call("zcode answer replay", zcode, observer).run(
        "trisession_send_message", {"taskId": task, "toRole": "opencode",
                                    "kind": "answer", "body": "six-branch answer",
                                    "replyTo": question_id})
    after_messages = len(service.store.rows("messages", task_id=task))
    check("six Q&A replay adds 0", q_replay.get("duplicate") is True
          and a_replay.get("duplicate") is True and before_messages == after_messages,
          {"before": before_messages, "after": after_messages})

    submits = {}
    for endpoint, client in clients.items():
        artifact = Path(case["artifacts"]) / f"{endpoint}.md"
        digest = sha(artifact)
        result = Call(f"{endpoint} six submit", client, observer).run(
            "trisession_submit_result", {
                "taskId": task, "claimReceiptId": claims[endpoint]["claimReceiptId"],
                "summary": f"{endpoint} six result",
                "assertions": [{"name": "six", "passed": True}],
                "evidence": [{"path": str(artifact), "sha256": digest}],
                "artifacts": [{"id": f"{endpoint}.md", "name": f"{endpoint}.md",
                               "path": str(artifact), "sha256": digest}], "runNo": 1})
        submits[endpoint] = result
        check(f"six {endpoint} submit", result.get("state") == "accepted", result)
        replay = Call(f"{endpoint} six submit replay", client, observer).run(
            "trisession_submit_result", {
                "taskId": task, "claimReceiptId": claims[endpoint]["claimReceiptId"],
                "summary": f"{endpoint} six result",
                "assertions": [{"name": "six", "passed": True}],
                "evidence": [{"path": str(artifact), "sha256": digest}],
                "artifacts": [{"id": f"{endpoint}.md", "name": f"{endpoint}.md",
                               "path": str(artifact), "sha256": digest}], "runNo": 1})
        check(f"six {endpoint} submit replay", replay.get("receiptId") == result.get("receiptId"),
              replay)

    board_submitted = service.board(task)
    check("six after submit external handed_back",
          len(board_submitted.get("branches", [])) == 6
          and all(b.get("status") == "handed_back" for b in board_submitted["branches"]
                  if b.get("role") != "codex"), board_submitted["branches"])
    for role in ("opencode", "zcode"):
        card = next(b for b in board_submitted["branches"] if b.get("role") == role)
        check(f"six {role} handback awaiting review", card.get("status") == "handed_back"
              and card.get("wake_state") == "blocked", card)
    for client in clients.values():
        client.close()

    reviews = {}
    for endpoint in EXTERNAL:
        handback = service._latest_receipt(task, endpoint, "handback", "accepted")
        check(f"six {endpoint} one handback", handback is not None
              and len(service.store.rows("receipts", task_id=task, role=endpoint,
                                         kind="handback", state="accepted")) == 1,
              handback)
        review = service.review(task_id=task, role=endpoint, decision="accept",
                                attempt_no=1, handback_id=handback["receipt_id"],
                                note="six synthetic review", actor="codex")
        reviews[endpoint] = review["receipt"]["receipt_id"]
        check(f"six {endpoint} review", review["receipt"]["state"] == "accepted", review)
    accepted = service.accept_task(task_id=task, note="six synthetic final", actor="codex")
    check("six Codex final acceptance once", accepted.get("applied") is True,
          accepted)
    again = service.accept_task(task_id=task, note="six synthetic final", actor="codex")
    check("six final acceptance replay", again.get("duplicate") is True, again)
    board_done = service.board(task)
    check("six after acceptance 6/6 reviewed",
          len(board_done.get("branches", [])) == 6
          and all(b.get("review") == "accepted" for b in board_done["branches"]),
          board_done["branches"])

    # New endpoint auth: 3 cases x 2 operations for each of OpenCode/ZCode.
    auth_before = obs_count(observer)
    new_auth = []
    expected = {
        "auth_oc_missing": "endpoint_unknown",
        "auth_oc_nontarget": "mcp_branch_missing",
        "auth_oc_unverified": "mcp_binding_unverified",
        "auth_zc_missing": "endpoint_unknown",
        "auth_zc_nontarget": "mcp_branch_missing",
        "auth_zc_unverified": "mcp_binding_unverified",
    }
    for role in case["newAuthRoles"]:
        client, diag = start_if_possible(CAND, work, role, observer, run_id)
        adapter = client is None
        claim_result = submit_result = None
        if client is not None:
            claim_result = Call(f"{role} claim", client, observer).run(
                "trisession_claim_task", {"taskId": case["newAuthTask"]})
            submit_result = Call(f"{role} submit", client, observer).run(
                "trisession_submit_result", {"taskId": case["newAuthTask"],
                                             "claimReceiptId": "CLM-NONE",
                                             "summary": "denied", "artifacts": []})
            client.close()
        if adapter:
            claim_result = {"ok": False, "adapter": True,
                            "meta": {"errorCode": "endpoint_unknown"}, "detail": diag}
            submit_result = dict(claim_result)
        codes = {(claim_result or {}).get("meta", {}).get("errorCode"),
                 (submit_result or {}).get("meta", {}).get("errorCode")}
        new_auth.append({"role": role, "adapterRejected": adapter,
                         "claim": claim_result, "submit": submit_result,
                         "codes": sorted(c for c in codes if c)})
        check(f"{role} claim denied", claim_result.get("ok") is False, claim_result)
        check(f"{role} submit denied", submit_result.get("ok") is False, submit_result)
        check(f"{role} expected error", expected[role] in codes, sorted(codes))
    new_received = obs_count(observer) - auth_before
    check("new auth coordinator received 8 denials (4 adapter 0)", new_received == 8,
          {"before": auth_before, "after": obs_count(observer)})
    check("new auth 12/12", len(new_auth) == 6
          and all(not x["claim"].get("ok") and not x["submit"].get("ok") for x in new_auth),
          new_auth)

    # Cross-endpoint claim is 4/4 denied.
    cross = []
    for endpoint, target_task in (("opencode", case["crossOpenTask"]),
                                  ("zcode", case["crossZcodeTask"])):
        client, diag = start_if_possible(CAND, work, endpoint, observer, run_id)
        if client is None:
            check(f"cross start {endpoint}", False, diag)
            cross.append({"endpoint": endpoint, "start": diag})
            continue
        claim_result = Call(f"{endpoint} cross claim", client, observer).run(
            "trisession_claim_task", {"taskId": target_task})
        submit_result = Call(f"{endpoint} cross submit", client, observer).run(
            "trisession_submit_result", {"taskId": target_task, "claimReceiptId": "CLM-CROSS",
                                         "summary": "cross denied", "artifacts": []})
        cross.extend([{"endpoint": endpoint, "claim": claim_result},
                      {"endpoint": endpoint, "submit": submit_result}])
        check(f"cross {endpoint} claim denied", claim_result.get("ok") is False, claim_result)
        check(f"cross {endpoint} submit denied", submit_result.get("ok") is False, submit_result)
        client.close()
    check("cross 4/4 rejected", len(cross) == 4, cross)

    # Independent readback.
    readback = read_six(work, case, run_id)
    check("six readback ok", readback["ok"] is True, readback)
    caps = {host: json.loads((CAND / "hosts" / host / "capabilities.json").read_text(
        encoding="utf-8")) for host in ("opencode", "zcode")}
    check("new host wake blocked", all(c.get("wake", {}).get("state") == "blocked"
                                       for c in caps.values()), caps)

    report = {
        "ok": not FAILURES,
        "runId": run_id,
        "candidate": str(CAND),
        "caseCount": len(CASES),
        "failures": FAILURES,
        "cases": CASES,
        "calls": CALLS,
        "claims": claims,
        "submits": submits,
        "reviews": reviews,
        "newAuth": new_auth,
        "cross": cross,
        "hostCapabilities": caps,
        "board": {"initial": initial, "claimed": board_claimed,
                  "submitted": board_submitted, "accepted": board_done},
        "observer": {"business": obs_count(observer),
                     "byEndpoint": {endpoint: obs_count(observer, endpoint)
                                    for endpoint in (*EXTERNAL, *case["newAuthRoles"])},
                     "protocol": {"initialize": sum(1 for r in obs_records(observer)
                                                    if r.get("method") == "initialize"),
                                  "tools/list": sum(1 for r in obs_records(observer)
                                                    if r.get("method") == "tools/list")}},
        "readback": readback,
        "fourBranchBoard": len(four_board.get("branches", [])),
    }
    (work / "evidence" / "six-result.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("ok", "runId", "caseCount", "failures",
                                             "observer", "readback")},
                     ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def read_six(work: Path, case: dict, run_id: str) -> dict:
    db = work / "state" / "synthetic" / "hub.sqlite3"
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    out = {"ok": False, "runId": run_id, "branches": {}, "newAuth": {}, "cross": {},
           "messages": {}}
    try:
        task = case["taskSix"]
        for role in ("codex", *EXTERNAL):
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
            artifact = handbacks[0]["artifacts_json"] if handbacks else ""
            actual = sha(Path(json.loads(artifact)[0]["path"])) if artifact else ""
            registered = json.loads(artifact)[0]["sha256"].upper() if artifact else ""
            out["branches"][role] = {
                "attempts": len(attempts), "attemptState": attempts[0]["state"] if attempts else None,
                "writeState": attempts[0]["write_state"] if attempts else None,
                "claims": len(claims), "claimId": claims[0]["receipt_id"] if claims else None,
                "handbacks": len(handbacks),
                "handbackId": handbacks[0]["receipt_id"] if handbacks else None,
                "reviews": len(reviews), "status": branch["status"],
                "reviewState": branch["review_state"], "registeredSha": registered,
                "actualSha": actual, "wakeState": branch["wake_state"],
            }
        task_row = dict(conn.execute("SELECT * FROM tasks WHERE task_id=?", (task,)).fetchone())
        out["taskStatus"] = task_row["status"]
        out["acceptanceState"] = task_row["acceptance_state"]
        out["publishEvents"] = conn.execute(
            "SELECT count(*) FROM events WHERE type='task.created' AND task_id=?",
            (task,)).fetchone()[0]
        out["acceptEvents"] = conn.execute(
            "SELECT count(*) FROM events WHERE type='task.accepted' AND task_id=?",
            (task,)).fetchone()[0]
        for role in case["newAuthRoles"]:
            out["newAuth"][role] = {
                "attempts": conn.execute("SELECT count(*) FROM attempts WHERE task_id=? AND role=?",
                                         (case["newAuthTask"], role)).fetchone()[0],
                "claims": conn.execute("SELECT count(*) FROM receipts WHERE task_id=? AND role=? "
                                       "AND kind='claim'", (case["newAuthTask"], role)).fetchone()[0],
                "handbacks": conn.execute("SELECT count(*) FROM receipts WHERE task_id=? AND role=? "
                                          "AND kind='handback'", (case["newAuthTask"], role)).fetchone()[0],
            }
        for name, key in (("crossOpenTask", "opencode"), ("crossZcodeTask", "zcode")):
            out["cross"][key] = {
                "attempts": conn.execute("SELECT count(*) FROM attempts WHERE task_id=?",
                                         (case[name],)).fetchone()[0],
                "claims": conn.execute("SELECT count(*) FROM receipts WHERE task_id=? AND kind='claim'",
                                       (case[name],)).fetchone()[0],
            }
        messages = [dict(r) for r in conn.execute(
            "SELECT msg_id, from_role, to_role, kind, refs, state FROM messages "
            "WHERE task_id=? ORDER BY created_at", (task,))]
        out["messages"] = {"count": len(messages),
                           "question": sum(1 for m in messages if m["kind"] == "question"),
                           "answer": sum(1 for m in messages if m["kind"] == "answer"),
                           "rows": messages}
        checks = {
            "six_branches": len(out["branches"]) == 6,
            "five_external_one_attempt": all(out["branches"][r]["attempts"] == 1
                                             for r in EXTERNAL),
            "five_external_one_claim": all(out["branches"][r]["claims"] == 1 for r in EXTERNAL),
            "five_external_one_handback": all(out["branches"][r]["handbacks"] == 1
                                              for r in EXTERNAL),
            "five_external_reviewed": all(out["branches"][r]["reviews"] == 1 for r in EXTERNAL),
            "artifacts_match": all(out["branches"][r]["registeredSha"]
                                   == out["branches"][r]["actualSha"]
                                   and out["branches"][r]["actualSha"] for r in EXTERNAL),
            "task_accepted": out["taskStatus"] == "accepted"
                             and out["acceptanceState"] == "accepted",
            "publish_once": out["publishEvents"] == 1,
            "accept_once": out["acceptEvents"] == 1,
            "new_auth_zero": all(v == {"attempts": 0, "claims": 0, "handbacks": 0}
                                 for v in out["newAuth"].values()),
            "cross_zero": all(v["attempts"] == 0 and v["claims"] == 0
                              for v in out["cross"].values()),
            "messages_two": out["messages"]["count"] == 2
                            and out["messages"]["question"] == 1
                            and out["messages"]["answer"] == 1,
        }
        out["checks"] = checks
        out["ok"] = all(checks.values())
    finally:
        conn.close()
    return out


def finish(work, run_id, observer, service, case):
    report = {"ok": False, "runId": run_id, "failures": FAILURES, "cases": CASES,
              "observer": obs_count(observer)}
    (work / "evidence" / "six-result.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
