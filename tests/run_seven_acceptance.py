"""Exercise all seven branches against one disposable coordinator and ledger."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from threading import Barrier

from setup_case import (
    BINDINGS, CAND, binding_payload, complete_codex, confirm_attempt_stop,
    endpoint_payload, write_endpoint,
)
from mcp_client import McpClient
from trisession.adapters import build_registry
from trisession.core import DomainError, Service
from trisession.snapshot import build_snapshot


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def error_code(result: dict) -> str | None:
    assert result.get("ok") is False, result
    return result["meta"].get("errorCode")


def blocked(action, code: str) -> str:
    try:
        action()
    except DomainError as error:
        assert error.code == code, (code, error.code)
        return error.code
    raise AssertionError(f"expected {code}")


def exchange(clients, task: str, sender: str, recipient: str) -> dict:
    def inbox(role):
        result = clients[role].call("trisession_read_inbox", {"taskId": task})
        assert result["ok"], result
        return {message["msgId"]: message for message in result["messages"]}

    question_payload = {"taskId": task, "toRole": recipient, "kind": "question",
                        "body": f"synthetic question {sender} to {recipient}"}
    question = clients[sender].call("trisession_send_message", question_payload)
    assert question["ok"], question
    question_id = question["message"]["msg_id"]
    received_question = inbox(recipient)[question_id]
    assert (received_question["fromRole"], received_question["toRole"],
            received_question["kind"], received_question["body"]) == (
        sender, recipient, "question", question_payload["body"]
    )
    answer_payload = {"taskId": task, "toRole": sender, "kind": "answer",
                      "replyTo": received_question["msgId"],
                      "body": f"synthetic answer {recipient} to {sender}"}
    answer = clients[recipient].call("trisession_send_message", answer_payload)
    assert answer["ok"], answer
    answer_id = answer["message"]["msg_id"]
    received_answer = inbox(sender)[answer_id]
    assert (received_answer["fromRole"], received_answer["toRole"], received_answer["kind"],
            received_answer["body"]) == (recipient, sender, "answer", answer_payload["body"])
    assert f"reply-to:{question_id}" in received_answer["refs"]
    bystanders = sorted(set(clients) - {sender, recipient, "antigravity_other"})
    for bystander in bystanders:
        assert not {question_id, answer_id} & inbox(bystander).keys()
    assert clients[sender].call("trisession_send_message", question_payload)["duplicate"]
    assert clients[recipient].call("trisession_send_message", answer_payload)["duplicate"]
    return {"sender": sender, "recipient": recipient, "question": question_id, "answer": answer_id,
            "isolatedFrom": bystanders}


def readback(root: Path, task: str, paused_task: str, artifact_dir: Path,
             roles: list[str], receipts: dict) -> dict:
    with closing(sqlite3.connect((root / "synthetic" / "hub.sqlite3").as_uri() + "?mode=ro",
                                 uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT role, status FROM branches WHERE task_id=?", (task,)).fetchall()
        assert {r["role"]: r["status"] for r in rows} == dict.fromkeys(roles, "reviewed")
        audits = {}
        for role in roles:
            attempts = conn.execute(
                "SELECT attempt_no, state FROM attempts WHERE task_id=? AND role=?", (task, role)
            ).fetchall()
            assert [tuple(r) for r in attempts] == [("1", "handed_back")], (role, attempts)
            entries = conn.execute(
                "SELECT kind, receipt_id, artifacts_json FROM receipts "
                "WHERE task_id=? AND role=? AND state='accepted'", (task, role)
            ).fetchall()
            assert sorted(r["kind"] for r in entries) == (
                ["handback", "review", "stop_confirm"] if role == "codex"
                else ["claim", "handback", "review", "stop_confirm"]
            ), (role, [r["kind"] for r in entries])
            by_kind = {r["kind"]: r for r in entries}
            entry = by_kind["handback"]
            [artifact] = json.loads(entry["artifacts_json"])
            expected_artifact = artifact_dir / f"{role}.md"
            assert Path(artifact["path"]).resolve() == expected_artifact.resolve()
            assert sha(expected_artifact) == artifact["sha256"].upper()
            if role != "codex":
                assert entry["receipt_id"] == receipts[role]["handback"]
                assert by_kind["claim"]["receipt_id"] == receipts[role]["claim"]
            audits[role] = {"attempts": len(attempts), "handback": entry["receipt_id"],
                            "claim": by_kind["claim"]["receipt_id"] if "claim" in by_kind else None,
                            "artifactSha256": artifact["sha256"].upper()}
        assert len({audit["artifactSha256"] for audit in audits.values()}) == len(roles)
        assert conn.execute(
            "SELECT count(*) FROM events WHERE task_id=? AND type='task.created' AND actor='codex'",
            (task,)
        ).fetchone()[0] == 1
        assert [tuple(r) for r in conn.execute(
            "SELECT actor FROM events WHERE task_id=? AND type='task.accepted'", (task,)
        )] == [("codex",)]
        assert [tuple(r) for r in conn.execute(
            "SELECT kind, count(*) FROM messages WHERE task_id=? GROUP BY kind ORDER BY kind",
            (task,)
        )] == [("answer", 3), ("question", 3)]
        paused = conn.execute(
            "SELECT branches.status AS branch_status, branches.pause_state, attempts.role, "
            "attempts.attempt_no, attempts.write_state, attempts.stop_state "
            "FROM tasks JOIN branches USING(task_id) JOIN attempts USING(task_id,role) "
            "WHERE task_id=?", (paused_task,)
        ).fetchall()
        assert [tuple(r) for r in paused] == [("blocked", "pending", "antigravity",
                                               "1", "writing", "unconfirmed")]
        return {"branches": audits, "paused": dict(paused[0]), "messages": 6, "finalAccepts": 1,
                "published": 1}


def main(work: Path, *, mvp: bool = False) -> None:
    if work.exists() and (not work.is_dir() or any(work.iterdir())):
        raise ValueError("seven acceptance requires an empty work directory")
    run_id = os.environ["TRISESSION_RUN_ID"]
    root, config, evidence = (work / name for name in ("state", "config", "evidence"))
    evidence.mkdir(parents=True)
    service = Service(root, build_registry(root, config, mode="synthetic"), source="synthetic")
    plan = json.loads((CAND / "fixtures" / "plan-seven.example.json").read_text(encoding="utf-8"))
    if mvp:
        plan["participants"] = [entry for entry in plan["participants"] if entry["participant"] != "zcode"]
    roles = [entry["participant"] for entry in plan["participants"]]
    external = [role for role in roles if role != "codex"]
    assert set(roles) == ({"codex", "dsh", "kimicode", "kimiwork", "opencode", "antigravity"}
                          if mvp else {"codex", "dsh", "kimicode", "kimiwork", "opencode", "zcode", "antigravity"})
    for role in roles:
        host, session, harness, transport = BINDINGS[role]
        service.bind(**binding_payload(role, host, session, harness, transport))
        if role != "codex":
            write_endpoint(config, endpoint_payload(role, role, host, session, work))
    host, session, _, _ = BINDINGS["antigravity"]
    write_endpoint(config, endpoint_payload("antigravity_other", "antigravity", host,
                                           session + "-other", work))
    task = service.create_task(title=plan["title"], scope=plan["scope"],
                               plan=plan["participants"])["task"]["task_id"]
    assert {row["role"] for row in service.board(task)["branches"]} == set(roles)
    artifact_dir = work / "artifacts"
    artifact_dir.mkdir()
    for role in roles:
        (artifact_dir / f"{role}.md").write_text(f"synthetic seven-branch result {role}\n",
                                                encoding="utf-8")
    codex_artifact = artifact_dir / "codex.md"
    complete_codex(service, task, codex_artifact, codex_artifact, sha(codex_artifact))
    observer = evidence / "seven-observer.jsonl"
    with ExitStack() as stack:
        clients = {}
        canonical = json.loads((CAND / "mcp" / "tools.json").read_text(encoding="utf-8"))
        expected_tools = {tool["name"] for tool in canonical["tools"]}
        for role in (*external, "antigravity_other"):
            client = McpClient(CAND, work, role, observer, run_id)
            stack.callback(client.close)
            assert set(client.tools) == expected_tools and len(client.tools) == 5
            clients[role] = client
        for role in external:
            listing = clients[role].call("trisession_list_tasks", {"taskId": task})
            assert listing["ok"] and [item["taskId"] for item in listing["tasks"]] == [task], listing
        gate = Barrier(len(external), timeout=15)

        def claim(role):
            gate.wait()
            result = clients[role].call("trisession_claim_task", {"taskId": task})
            assert result["ok"] and result["attempt"] == 1 and not result["duplicate"], result
            return result["claimReceiptId"]

        with ThreadPoolExecutor(max_workers=len(external)) as pool:
            claims = dict(zip(external, pool.map(claim, external), strict=True))
        assert len(set(claims.values())) == len(external)
        for role in external:
            replay = clients[role].call("trisession_claim_task", {"taskId": task})
            assert replay["duplicate"] and replay["claimReceiptId"] == claims[role]
        peer_messages = [
            exchange(clients, task, "dsh", "kimicode"),
            exchange(clients, task, "opencode", "antigravity" if mvp else "zcode"),
            exchange(clients, task, "antigravity", "kimiwork"),
        ]
        wrong = clients["antigravity_other"]
        denied_claim = error_code(wrong.call("trisession_claim_task", {"taskId": task}))
        assert denied_claim == "mcp_session_mismatch", denied_claim
        receipts = {}
        for role in external:
            artifact = artifact_dir / f"{role}.md"
            data = {"path": str(artifact), "sha256": sha(artifact)}
            payload = {"taskId": task, "claimReceiptId": claims[role], "summary": "synthetic",
                       "assertions": [{"name": "complete", "passed": True}],
                       "evidence": [data], "artifacts": [{"id": artifact.name, **data}], "runNo": 1}
            if role == "antigravity":
                denied_submit = error_code(wrong.call("trisession_submit_result", payload))
                assert denied_submit == "mcp_session_mismatch", denied_submit
            result = clients[role].call("trisession_submit_result", payload)
            assert result["state"] == "accepted", result
            receipt = result["receiptId"]
            assert clients[role].call("trisession_submit_result", payload)["receiptId"] == receipt
            receipts[role] = {"claim": claims[role], "handback": receipt}
            service.review(task_id=task, role=role, decision="accept", attempt_no=1,
                           handback_id=receipt, actor="codex")
        blocked(lambda: service.accept_task(task_id=task, actor="antigravity"), "only_codex")
        assert service.accept_task(task_id=task, actor="codex")["applied"]
        assert service.accept_task(task_id=task, actor="codex")["duplicate"]
        # 终验后经公开 stop_confirm 补记停写确认并释放写锁，随后才能在同工作区新建暂停对比任务
        for role in external:
            confirm_attempt_stop(service, task, role, 1)

        original_hashes = {path.name: sha(path) for path in artifact_dir.iterdir()}
        paused_task = service.create_task(title="seven-branch stop control", scope=plan["scope"],
                                          plan=plan["participants"])["task"]["task_id"]
        ag = clients["antigravity"]
        assert ag.call("trisession_claim_task", {"taskId": paused_task})["ok"]
        timed_out = service.timeout(task_id=paused_task, role="antigravity")
        assert timed_out["ok"] and not timed_out["duplicate"]
        service = Service(root, build_registry(root, config, mode="synthetic"), source="synthetic")
        before_readback = build_snapshot(service, paused_task)["task"]
        assert before_readback["pause"]["pauseActive"]
        last_seq = service.store.last_seq()
        replay = service.timeout(task_id=paused_task, role="antigravity")
        assert replay["duplicate"] and replay["branch"]["pause_at"] == timed_out["branch"]["pause_at"]
        assert service.store.last_seq() == last_seq
        blocked(lambda: service.dispatch(task_id=paused_task, roles=["dsh"]), "task_closed")
        assert error_code(clients["dsh"].call(
            "trisession_claim_task", {"taskId": paused_task})) == "claim_closed"
        stop_error = blocked(lambda: service.stop_confirm(
            task_id=paused_task, role="antigravity", evidence="no synthetic stop proof",
            children_stopped=True, children_evidence="no independent child evidence",
        ), "stop_unverified")
        service = Service(root, build_registry(root, config, mode="synthetic"), source="synthetic")
        pause = build_snapshot(service, paused_task)["task"]
        assert pause["pause"]["pauseActive"] and pause["stage"]["label"] == "已暂停派工"
        blocked(lambda: service.dispatch(task_id=paused_task, roles=["dsh"]), "task_closed")
        blocked(lambda: service.create_task(title="attempted takeover", scope=plan["scope"]),
                "task_paused")
        assert error_code(clients["dsh"].call(
            "trisession_claim_task", {"taskId": paused_task})) == "claim_closed"
        assert {path.name: sha(path) for path in artifact_dir.iterdir()} == original_hashes
    calls = [json.loads(line) for path in evidence.glob("*__seven-observer.jsonl")
             for line in path.read_text(encoding="utf-8").splitlines()]
    assert calls and all(call.get("runId") == run_id for call in calls)
    protocol = {method: sum(call["method"] == method for call in calls)
                for method in ("initialize", "tools/list", "tools/call")}
    assert protocol == ({"initialize": 6, "tools/list": 6, "tools/call": 57} if mvp else
                        {"initialize": 7, "tools/list": 7, "tools/call": 65}), protocol
    report = {"ok": True, "runId": run_id, "source": "synthetic", "hostCalls": 0,
              "roles": roles, "concurrentClaims": len(claims), "peerMessages": peer_messages,
              "wrongSession": {"claim": denied_claim, "submit": denied_submit},
              "stop": {"code": stop_error, "pausedBeforeReadback": True, "recovery": "blocked"},
              "observer": protocol,
              "readback": readback(root, task, paused_task, artifact_dir, roles, receipts)}
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    (evidence / ("mvp-result.json" if mvp else "seven-result.json")).write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3) or (len(sys.argv) == 3 and sys.argv[2] != "--mvp"):
        raise SystemExit("usage: run_seven_acceptance.py WORK [--mvp]")
    main(Path(sys.argv[1]).resolve(), mvp=sys.argv[2:] == ["--mvp"])
