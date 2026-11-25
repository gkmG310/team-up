"""端到端场景夹具：全部通过 CLI 子进程驱动，使用合成数据，不接触真实会话。

覆盖：三端并行、上下文往返、Codex 自动回收、重复投递、错会话、错轮次、
错哈希、超时未停写、重启恢复。每条命令的退出码与 stdout 原样归档到 logs/。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
SRC = IMPL / "src"
CONFIG = IMPL / "config"
STAMP = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
ROOT = IMPL / "runs" / STAMP
STATE = IMPL / "state" / "scenarios" / STAMP
FIXTURES = IMPL / "fixtures"
CONFIG.mkdir(parents=True, exist_ok=True)
ROOT.mkdir(parents=True, exist_ok=True)
STATE.mkdir(parents=True, exist_ok=True)


def write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def sha(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def make_fixtures() -> dict:
    """构造无敏感数据的冻结候选夹具。"""
    good = FIXTURES / "candidate-good"
    wrong = FIXTURES / "candidate-wrong"
    for folder, exe, asar in ((good, b"fixture-exe-good", b"fixture-asar-good"),
                              (wrong, b"fixture-exe-wrong", b"fixture-asar-wrong")):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "app.exe").write_bytes(exe)
        (folder / "app.asar").write_bytes(asar)
    observed_good = {"commit": "fixture-commit-001",
                     "exe_sha256": sha(good / "app.exe"),
                     "asar_sha256": sha(good / "app.asar")}
    observed_wrong = {"commit": "fixture-commit-999",
                      "exe_sha256": sha(wrong / "app.exe"),
                      "asar_sha256": sha(wrong / "app.asar")}
    write_json(FIXTURES / "observed-good.json", observed_good)
    write_json(FIXTURES / "observed-wrong.json", observed_wrong)
    write_json(good / "candidate.json", observed_good)
    write_json(wrong / "candidate.json", observed_wrong)
    write_json(FIXTURES / "assertions.json", [{"name": "fixture-assert", "passed": True,
                                               "detail": "synthetic"}])
    evidence_file = FIXTURES / "evidence.log"
    evidence_file.write_text("synthetic-evidence", encoding="utf-8")
    write_json(FIXTURES / "evidence.json", [{"path": str(evidence_file),
                                             "sha256": sha(evidence_file)}])
    artifact_file = FIXTURES / "fixture-artifact.md"
    artifact_file.write_text("synthetic-artifact", encoding="utf-8")
    write_json(FIXTURES / "artifacts.json", [{"name": "fixture-artifact.md",
                                              "path": str(artifact_file),
                                              "sha256": sha(artifact_file)}])
    return {"good_dir": good, "wrong_dir": wrong, "good": observed_good, "wrong": observed_wrong}


class Scenario:
    def __init__(self, name: str, fixtures: dict):
        self.name = name
        self.fixtures = fixtures
        self.state = STATE / name
        self.state.mkdir(parents=True, exist_ok=True)
        self.logs = ROOT / name
        self.logs.mkdir(parents=True, exist_ok=True)
        self.steps: list[dict] = []
        self.assertions: list[dict] = []
        self.ok = True

    # ---- 驱动 ----
    def cli(self, *args: str, expect: int = 0) -> dict:
        cmd = [sys.executable, "-m", "trisession.cli", "--state-dir", str(self.state),
               "--config-dir", str(CONFIG), "--mode", "synthetic", *args]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        env["PYTHONIOENCODING"] = "utf-8"
        env["TRISESSION_ADAPTER_MODE"] = "synthetic"
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env,
                              cwd=str(IMPL))
        try:
            payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except ValueError:
            payload = {"raw": proc.stdout}
        step = {"seq": len(self.steps) + 1, "argv": args, "exit": proc.returncode,
                "stdout": payload, "stderr": proc.stderr[-2000:] if proc.stderr else ""}
        self.steps.append(step)
        if proc.returncode != expect:
            self.check(f"exit:{len(self.steps)}:{' '.join(args[:2])}", False,
                       f"期望退出码 {expect}，实际 {proc.returncode}；stderr={proc.stderr[-500:]}")
        return payload

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        self.assertions.append({"name": name, "passed": bool(cond), "detail": detail})
        if not cond:
            self.ok = False
        return bool(cond)

    def branch(self, task: str, role: str) -> dict:
        for item in self.cli("status", "--task", task)["branches"]:
            if item["role"] == role:
                return item
        return {}

    def ledger(self, role: str) -> dict:
        path = self.state / "synthetic" / "synthetic" / f"{role}.json"
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return {}

    def handback(self, task: str, role: str, attempt: int = 1, state: str = "final",
                 summary: str = "", observed: str = "", expect: int = 0) -> dict:
        args = ["handback", "--task", task, "--role", role, "--attempt", str(attempt),
                "--state", state, "--summary", summary or f"{role} 交回",
                "--assertions", str(FIXTURES / "assertions.json"),
                "--evidence", str(FIXTURES / "evidence.json"),
                "--artifacts", str(FIXTURES / "artifacts.json"),
                "--run-no", "1"]
        if observed:
            args += ["--observed", str(FIXTURES / observed)]
        return self.cli(*args, expect=expect)

    def review(self, task: str, role: str, decision: str = "accept", note: str = "ok",
               handback: dict | None = None) -> dict:
        if handback is None:
            receipts = [r for r in self.cli("status", "--task", task)["receipts"]
                        if r["role"] == role and r["kind"] == "handback" and r["state"] == "accepted"]
            receipts.sort(key=lambda item: item["created_at"])
            handback = receipts[-1] if receipts else {}
        if isinstance(handback, dict) and "receipt" in handback:
            handback = handback["receipt"]
        return self.cli("review", "--task", task, "--role", role, "--decision", decision,
                        "--attempt", str(int(handback.get("attempt_no") or 1)),
                        "--handback-id", str(handback.get("receipt_id") or ""),
                        "--note", note)

    def finish(self) -> dict:
        log_path = write_json(self.logs / "steps.json", {"scenario": self.name, "steps": self.steps})
        summary = {"scenario": self.name, "passed": self.ok,
                   "steps": len(self.steps),
                   "assertions": self.assertions,
                   "evidence": {"steps_log": str(log_path), "state_dir": str(self.state)}}
        write_json(self.logs / "summary.json", summary)
        return summary


def bind_all(sc: Scenario) -> None:
    sc.cli("bind", "--role", "codex", "--host", "codex-desktop",
           "--session-id", "codex-session-fixture", "--title", "调研官 | 新能力",
           "--account", "fixture", "--workspace", "pilot", "--host-version", "fixture",
           "--transport", "self")
    for role, host, sid, title in (
            ("dsh", "dsh-desktop", "dsh-session-fixture", "调研 | SampleApp"),
            ("kimi", "kimi-desktop", "kimi-session-fixture", "你是谁")):
        evidence = {"method": "fixture-manual-check",
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                    "host_version": "fixture-0.1", "host": host, "session_id": sid, "verified": True}
        path = write_json(sc.state / f"{role}.evidence.json", evidence)
        sc.cli("bind", "--role", role, "--host", host, "--session-id", sid, "--title", title,
               "--evidence", str(path), "--verified", "--account", "fixture",
               "--workspace", "pilot", "--host-version", "fixture", "--transport", "synthetic")


def scenario_parallel_accept(fx: dict) -> Scenario:
    sc = Scenario("01-parallel-accept", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "三端并行验收", "--scope", "fixture",
                  "--candidate", str(fx["good_dir"] / "candidate.json"))["task"]["task_id"]
    out = sc.cli("dispatch", "--task", task, "--roles", "codex,dsh,kimi",
                 "--candidate-dir", str(fx["good_dir"]), "--commit", "fixture-commit-001")
    sc.check("三端均投递成功", out.get("ok") is True, json.dumps(out.get("outcomes"), ensure_ascii=False))
    status = sc.cli("status", "--task", task)["branches"]
    sc.check("三端进入 running", all(b["status"] == "running" for b in status),
             json.dumps([b["status"] for b in status]))
    for role in ("codex", "dsh", "kimi"):
        hb = sc.handback(task, role, summary=f"{role} 交回（合成）", observed="observed-good.json")
        sc.review(task, role, "accept", "通过", hb)
    collected = sc.cli("collect", "--task", task)
    sc.check("交回与验收分离：collect 就绪", collected.get("ready_for_acceptance") is True, collected.get("gaps"))
    accepted = sc.cli("accept", "--task", task)
    sc.check("Codex 验收通过", accepted.get("applied") is True)
    sc.check("验收状态落库", sc.cli("status", "--task", task)["task"]["acceptance_state"] == "accepted")
    return sc


def scenario_context_roundtrip(fx: dict) -> Scenario:
    sc = Scenario("02-context-roundtrip", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "上下文往返")["task"]["task_id"]
    sc.cli("dispatch", "--task", task)
    sent = sc.cli("msg", "send", "--task", task, "--from", "codex", "--to", "dsh",
                  "--kind", "question", "--body", "这条的客群证据在哪？")
    sc.check("问题投递成功", sent.get("ok") is True, json.dumps(sent, ensure_ascii=False))
    answered = sc.cli("msg", "answer", "--task", task, "--msg-id", sent["message"]["msg_id"],
                      "--from", "dsh", "--body", "证据在 ev://dsh/2")
    sc.check("回答回传成功", answered.get("ok") is True, json.dumps(answered, ensure_ascii=False))
    sc.cli("msg", "send", "--task", task, "--from", "dsh", "--to", "codex",
           "--kind", "evidence", "--body", "摘要：客群证据已补", "--ref", "ev://dsh/2")
    messages = sc.cli("status", "--task", task)["messages"]
    sc.check("往返消息均留存", len(messages) == 3, f"messages={len(messages)}")
    sc.check("回答消息状态为 delivered", any(m["kind"] == "answer" and m["state"] == "delivered"
                                              for m in messages))
    return sc


def scenario_auto_collect(fx: dict) -> Scenario:
    sc = Scenario("03-auto-collect", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "自动回收",
                  "--candidate", str(fx["good_dir"] / "candidate.json"))["task"]["task_id"]
    sc.cli("dispatch", "--task", task, "--roles", "codex,dsh,kimi",
           "--candidate-dir", str(fx["good_dir"]), "--commit", "fixture-commit-001")
    handbacks = {}
    for role in ("codex", "dsh", "kimi"):
        handbacks[role] = sc.handback(task, role, summary=f"{role} 结果",
                                      observed="observed-good.json")
    pending = sc.cli("collect", "--task", task)
    sc.check("未评审时不可验收", pending.get("ready_for_acceptance") is False, pending.get("gaps"))
    sc.check("三份交回物已聚合", len(pending.get("artifacts", [])) == 3)
    for role in ("codex", "dsh", "kimi"):
        sc.review(task, role, "accept", "ok", handbacks[role])
    ready = sc.cli("collect", "--task", task)
    sc.check("评审后 collect 就绪", ready.get("ready_for_acceptance") is True, ready.get("gaps"))
    candidate = ready.get("candidate", {})
    sc.check("回收物带精确候选哈希",
             candidate.get("commit") == "fixture-commit-001"
             and candidate.get("exe_sha256") == fx["good"]["exe_sha256"]
             and candidate.get("asar_sha256") == fx["good"]["asar_sha256"],
             json.dumps(candidate, ensure_ascii=False))
    sc.check("回收物含三端回执哈希",
             len(ready.get("artifacts", [])) == 3
             and all(item.get("payload_sha256") for item in ready["artifacts"]))
    return sc


def scenario_duplicate_delivery(fx: dict) -> Scenario:
    sc = Scenario("04-duplicate-delivery", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "重复投递")["task"]["task_id"]
    sc.cli("dispatch", "--task", task)
    before = sc.branch(task, "dsh")
    ledger_before = list(sc.ledger("dsh").get("delivered", []))
    again = sc.cli("dispatch", "--task", task, "--roles", "dsh", expect=4)
    codes = [o.get("code") for o in again.get("outcomes", [])]
    sc.check("重复派发不推进", codes == ["already_dispatched"], str(codes))
    after_dispatch = sc.branch(task, "dsh")
    sc.check("重复派发后分支与尝试号未变",
             (before["status"], before["attempt"]) == (after_dispatch["status"], after_dispatch["attempt"])
             and len(sc.ledger("dsh").get("delivered", [])) == len(ledger_before),
             json.dumps([before, after_dispatch], ensure_ascii=False))
    first = sc.handback(task, "dsh", summary="第一次交回")
    second = sc.handback(task, "dsh", summary="第一次交回")
    sc.check("首次交回生效", first.get("applied") is True)
    sc.check("重复回执留档不推进", second.get("applied") is False and second.get("duplicate") is True)
    branch = [b for b in sc.cli("status", "--task", task)["branches"] if b["role"] == "dsh"][0]
    sc.check("重复回执后状态仍为 handed_back", branch["status"] == "handed_back", branch["status"])
    received = [r for r in sc.cli("status", "--task", task)["receipts"] if r["role"] == "dsh"]
    sc.check("重复回执只留一条", len(received) == 1, str(len(received)))
    return sc


def scenario_wrong_session(fx: dict) -> Scenario:
    sc = Scenario("05-wrong-session", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "错会话")["task"]["task_id"]
    sc.cli("sim", "expect", "--role", "dsh", "--session-id", "dsh-OTHER-session")
    out = sc.cli("dispatch", "--task", task, "--roles", "dsh", expect=4)
    detail = json.dumps(out.get("outcomes"), ensure_ascii=False)
    sc.check("错会话被拦截", "错会话" in detail or "错" in detail, detail)
    branch = [b for b in sc.cli("status", "--task", task)["branches"] if b["role"] == "dsh"][0]
    sc.check("错会话分支标记阻塞", branch["status"] == "blocked", branch["status"])
    inbox = json.loads((sc.state / "synthetic" / "synthetic" / "dsh.json").read_text(encoding="utf-8"))
    sc.check("错会话确实未投递", inbox.get("delivered") == [], json.dumps(inbox.get("delivered")))
    sc.cli("sim", "expect", "--role", "dsh", "--session-id", "dsh-session-fixture")
    retry = sc.cli("dispatch", "--task", task, "--roles", "dsh")
    sc.check("纠正会话后新尝试送达", retry.get("ok") is True and retry["outcomes"][0]["attempt"] == 2,
             json.dumps(retry.get("outcomes"), ensure_ascii=False))
    inbox = json.loads((sc.state / "synthetic" / "synthetic" / "dsh.json").read_text(encoding="utf-8"))
    sc.check("纠正后只投递一轮", len(inbox.get("delivered", [])) == 1, json.dumps(inbox.get("delivered")))
    return sc


def scenario_wrong_attempt(fx: dict) -> Scenario:
    sc = Scenario("06-wrong-attempt", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "错轮次")["task"]["task_id"]
    sc.cli("dispatch", "--task", task)
    before = sc.branch(task, "dsh")
    sc.handback(task, "dsh", attempt=9, summary="错轮次回执", expect=3)
    receipts = sc.cli("status", "--task", task)["receipts"]
    rejected = [r for r in receipts if r["state"] == "rejected"]
    sc.check("错轮次回执已留档", len(rejected) == 1 and "错轮次" in rejected[0]["detail"],
             json.dumps(rejected, ensure_ascii=False))
    after = sc.branch(task, "dsh")
    sc.check("错轮次不推进状态",
             (before["status"], before["attempt"], before["attempt_state"])
             == (after["status"], after["attempt"], after["attempt_state"]),
             json.dumps([before, after], ensure_ascii=False))
    return sc


def scenario_wrong_hash(fx: dict) -> Scenario:
    sc = Scenario("07-wrong-hash", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "错哈希",
                  "--candidate", str(fx["good_dir"] / "candidate.json"))["task"]["task_id"]
    sc.cli("dispatch", "--task", task, "--roles", "dsh",
           "--candidate-dir", str(fx["wrong_dir"]), "--commit", "fixture-commit-999", expect=4)
    branch = [b for b in sc.cli("status", "--task", task)["branches"] if b["role"] == "dsh"][0]
    sc.check("开工错哈希被拦截", branch["status"] == "blocked" and "候选" in (branch["blocker"] or ""),
             json.dumps(branch, ensure_ascii=False))
    sc.cli("dispatch", "--task", task, "--roles", "dsh",
           "--candidate-dir", str(fx["good_dir"]), "--commit", "fixture-commit-001")
    sc.handback(task, "dsh", summary="回执带错哈希", observed="observed-wrong.json", expect=4)
    receipts = [r for r in sc.cli("status", "--task", task)["receipts"] if r["state"] == "rejected"]
    sc.check("回执错哈希留档", any("候选哈希不符" in r["detail"] for r in receipts),
             json.dumps(receipts, ensure_ascii=False))
    good = sc.handback(task, "dsh", summary="回执哈希一致", observed="observed-good.json")
    sc.check("哈希一致后交回生效", good.get("applied") is True)
    return sc


def scenario_timeout_unconfirmed(fx: dict) -> Scenario:
    sc = Scenario("08-timeout-unconfirmed", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "超时未停写")["task"]["task_id"]
    sc.cli("dispatch", "--task", task)
    sc.cli("timeout", "--task", task, "--role", "dsh", "--note", "超过 10 分钟无回执")
    timed_out = sc.branch(task, "dsh")
    sc.check("超时后标记停写未确认",
             timed_out["attempt_state"] == "timed_out" and timed_out["stop_state"] == "unconfirmed"
             and not timed_out["children_stop_state"],
             json.dumps(timed_out, ensure_ascii=False))
    blocked = sc.cli("dispatch", "--task", task, "--roles", "dsh", expect=4)
    sc.check("超时未确认禁止重派", blocked["code"] == "task_closed",
             json.dumps(blocked, ensure_ascii=False))
    unchanged = sc.branch(task, "dsh")
    sc.check("拒绝重派后状态未变",
             (unchanged["attempt"], unchanged["attempt_state"]) == (1, "timed_out"),
             json.dumps(unchanged, ensure_ascii=False))
    sc.cli("stop-confirm", "--task", task, "--role", "dsh", "--attempt", "1",
           "--evidence", "进程已退出", expect=4)
    sc.check("缺子任务确认仍被拒", sc.branch(task, "dsh")["attempt_state"] == "timed_out")
    sc.cli("stop-confirm", "--task", task, "--role", "dsh", "--attempt", "1",
           "--evidence", "进程已退出", "--children-stopped", "--children-evidence", "子任务同步退出",
           expect=4)
    sc.check("未获适配器停写确认仍被拒", sc.branch(task, "dsh")["attempt_state"] == "timed_out")
    sc.cli("sim", "stopped", "--role", "dsh", "--task", task, "--attempt", "1")
    sc.cli("stop-confirm", "--task", task, "--role", "dsh", "--attempt", "1",
           "--evidence", "进程已退出", "--children-stopped", "--children-evidence", "子任务同步退出")
    stopped = sc.branch(task, "dsh")
    sc.check("停写与子任务均已确认",
             stopped["attempt_state"] == "stopped" and stopped["stop_state"] == "confirmed"
             and stopped["children_stop_state"] == "confirmed",
             json.dumps(stopped, ensure_ascii=False))
    retry = sc.cli("dispatch", "--task", task, "--roles", "dsh")
    sc.check("确认停写后允许新尝试", retry["outcomes"][0]["attempt"] == 2,
             json.dumps(retry.get("outcomes"), ensure_ascii=False))
    return sc


def scenario_restart_recovery(fx: dict) -> Scenario:
    sc = Scenario("09-restart-recovery", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "重启恢复")["task"]["task_id"]
    sc.cli("dispatch", "--task", task)
    sc.cli("msg", "send", "--task", task, "--from", "codex", "--to", "dsh",
           "--kind", "question", "--body", "重启前的问题")
    sc.handback(task, "dsh", state="draft", summary="重启前交回草稿")
    before = sc.cli("status", "--task", task)
    # 每条 cli 调用都是新进程：这里本身就是"重启后再读"
    reopened = sc.cli("status", "--task", task)
    sc.check("重启后完整状态一致", before == reopened,
             json.dumps(sorted(set(before) - set(reopened)), ensure_ascii=False))
    sc.check("重启后尝试号与尝试状态仍在",
             all(b["attempt_state"] for b in before["branches"] if b["attempt"] > 0),
             json.dumps(before["branches"], ensure_ascii=False))
    rebuilt = sc.cli("rebuild")
    sc.check("事件日志可重建投影", rebuilt.get("replayed_events", 0) > 0, json.dumps(rebuilt))
    after_rebuild = sc.cli("status", "--task", task)
    sc.check("重建后完整状态一致", before == after_rebuild,
             json.dumps([before, after_rebuild], ensure_ascii=False)[:800])
    rebuilt_again = sc.cli("rebuild")
    sc.check("重复重建幂等", rebuilt["replayed_events"] == rebuilt_again["replayed_events"])
    sc.check("重建后尝试行未丢失",
             all(b["attempt_state"] for b in after_rebuild["branches"] if b["attempt"] > 0))
    dup = sc.handback(task, "dsh", state="draft", summary="重启前交回草稿")
    sc.check("重启后重复回执仍不推进", dup.get("applied") is False and dup.get("duplicate") is True,
             json.dumps(dup, ensure_ascii=False))
    return sc


def scenario_queued_poll(fx: dict) -> Scenario:
    sc = Scenario("10-queued-poll", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "忙时排队")["task"]["task_id"]
    sc.cli("sim", "set", "--role", "dsh", "--status", "busy")
    result = sc.cli("dispatch", "--task", task, "--roles", "dsh")
    sc.check("忙时进入排队", result["outcomes"][0]["code"] == "queued", json.dumps(result.get("outcomes")))
    branch = sc.branch(task, "dsh")
    sc.check("排队时分支状态为 queued", branch["status"] == "queued", branch["status"])
    ledger_before = list(sc.ledger("dsh").get("delivered", []))
    sc.check("排队期间未实际投递", ledger_before == [], str(ledger_before))
    sc.cli("sim", "set", "--role", "dsh", "--status", "idle")
    polled = sc.cli("poll", "--task", task)
    sc.check("poll 推进排队投递", any(item["role"] == "dsh" and item["state"] == "delivered"
                                     for item in polled.get("advanced", [])),
             json.dumps(polled, ensure_ascii=False))
    after = sc.branch(task, "dsh")
    sc.check("poll 后尝试为 delivered",
             after["status"] == "running" and after["attempt_state"] == "delivered",
             json.dumps(after, ensure_ascii=False))
    return sc


def scenario_invalid_roles(fx: dict) -> Scenario:
    sc = Scenario("11-invalid-roles", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "非法角色")["task"]["task_id"]
    before = sc.cli("status", "--task", task)
    sc.cli("dispatch", "--task", task, "--roles", "dsh,foo", expect=2)
    after = sc.cli("status", "--task", task)
    sc.check("非法角色零副作用", before == after,
             json.dumps([before["branches"], after["branches"]], ensure_ascii=False))
    sc.check("非法角色未产生投递", sc.ledger("dsh").get("delivered", []) == [])
    sc.cli("dispatch", "--task", task, "--roles", "dsh,dsh", expect=2)
    sc.check("重复角色零副作用", sc.cli("status", "--task", task) == before)
    return sc


def scenario_cancel_safety(fx: dict) -> Scenario:
    sc = Scenario("12-cancel-safety", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "取消安全")["task"]["task_id"]
    sc.cli("dispatch", "--task", task)
    sc.cli("task", "cancel", "--task", task, "--reason", "尝试耗尽")
    sc.cli("task", "create", "--title", "取消未确认前的新任务", expect=3)
    sc.cli("task", "cancel-confirm", "--task", task, expect=4)
    sc.cli("task", "cancel-stop", "--task", task, "--role", "dsh",
           "--evidence", "进程退出", expect=4)
    sc.cli("sim", "stopped", "--role", "dsh", "--task", task, "--attempt", "1")
    sc.cli("sim", "stopped", "--role", "kimi", "--task", task, "--attempt", "1")
    sc.cli("task", "cancel-stop", "--task", task, "--role", "dsh", "--evidence", "进程退出",
           "--children-stopped", "--children-evidence", "子任务已退出")
    sc.cli("task", "cancel-stop", "--task", task, "--role", "kimi", "--evidence", "进程退出",
           "--children-stopped", "--children-evidence", "子任务已退出")
    sc.cli("task", "cancel-stop", "--task", task, "--role", "codex", "--evidence", "主会话停止本轮",
           "--children-stopped", "--children-evidence", "窗口分支已停止")
    confirmed = sc.cli("task", "cancel-confirm", "--task", task)
    sc.check("停写确认后才释放名额", confirmed.get("applied") is True,
             json.dumps(confirmed, ensure_ascii=False))
    status = sc.cli("status", "--task", task)
    sc.check("任务与分支均标记取消",
             status["task"]["status"] == "cancelled"
             and all(b["status"] == "cancelled" for b in status["branches"]))
    sc.check("取消后可建新任务", sc.cli("task", "create", "--title", "取消后任务").get("ok") is True)
    return sc


def scenario_snapshot_safety(fx: dict) -> Scenario:
    sc = Scenario("13-snapshot-safety", fx)
    bind_all(sc)
    task = sc.cli("task", "create", "--title", "快照安全")["task"]["task_id"]
    sc.cli("dispatch", "--task", task)
    sc.cli("msg", "send", "--task", task, "--from", "codex", "--to", "dsh",
           "--kind", "question", "--body", "绝密正文不得出现在看板")
    snapshot = sc.cli("snapshot", "--task", task)["snapshot"]
    text = json.dumps(snapshot, ensure_ascii=False)
    sc.check("快照标明合成来源", snapshot["synthetic"] is True and snapshot["task"]["source"] == "synthetic")
    sc.check("快照不含消息正文", "绝密正文" not in text)
    sc.check("快照不含原始会话 ID", "dsh-session-fixture" not in text)
    sc.check("契约版本与来源正确",
             snapshot["contractVersion"] == "2.1.0"
             and snapshot["contractStatus"] == "frozen-for-codex-review"
             and snapshot["source"]["kind"] == "synthetic"
             and snapshot["source"]["connectedToNativeSessions"] is False)
    sc.check("八状态映射存在", all(agent["activity"]["state"] for agent in snapshot["agents"]))
    board = sc.cli("board", "--task", task)["board"]
    sc.check("board 与 snapshot 同一投影", board == snapshot)
    return sc


def scenario_four_participants(fx: dict) -> Scenario:
    sc = Scenario("14-four-participants", fx)
    bind_all(sc)
    evidence = {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
                "host_version": "fixture", "host": "synthetic-desktop",
                "session_id": "extra-session-fixture", "verified": True}
    ev_path = write_json(sc.state / "extra.evidence.json", evidence)
    sc.cli("bind", "--role", "extra", "--host", "synthetic-desktop",
           "--session-id", "extra-session-fixture", "--title", "合成扩展端 · 非试点",
           "--account", "fixture", "--workspace", "pilot", "--host-version", "fixture",
           "--transport", "synthetic", "--harness", "synthetic-extra",
           "--evidence", str(ev_path), "--verified")
    plan = [
        {"participant": "codex", "harness": "codex", "session": "codex",
         "task_role": "派工与合并", "write_scope": "scope:merge"},
        {"participant": "dsh", "harness": "dsh", "session": "dsh",
         "task_role": "实现", "write_scope": "scope:branch"},
        {"participant": "kimi", "harness": "kimi", "session": "kimi",
         "task_role": "证据核对", "write_scope": "scope:evidence"},
        {"participant": "extra", "harness": "synthetic-extra", "session": "extra",
         "task_role": "合成扩展端 · 非试点", "write_scope": "scope:demo"},
    ]
    plan_path = write_json(sc.state / "plan-four.json", plan)
    task = sc.cli("task", "create", "--title", "四端合成", "--plan", str(plan_path))["task"]["task_id"]
    result = sc.cli("dispatch", "--task", task)
    sc.check("四端全部投递", result.get("ok") is True and len(result["outcomes"]) == 4,
             json.dumps(result, ensure_ascii=False))
    snapshot = sc.cli("snapshot", "--task", task)["snapshot"]
    sc.check("快照包含四个参与者", len(snapshot["agents"]) == 4)
    extra = next(agent for agent in snapshot["agents"] if agent.get("name") == "extra")
    sc.check("第四端标记合成扩展且非试点",
             extra["harness"] == "synthetic-extra" and "非试点" in extra["role"])
    sc.check("第四端只出现在快照不影响默认三端",
             [agent["id"] for agent in snapshot["agents"]][:3] == ["codex", "dsh", "kimi"])
    return sc


def scenario_role_switch(fx: dict) -> Scenario:
    sc = Scenario("15-role-switch", fx)
    bind_all(sc)
    plan_a = write_json(sc.state / "plan-a.json", [
        {"participant": "codex", "harness": "codex", "session": "codex",
         "task_role": "派工与合并", "write_scope": "scope:merge"},
        {"participant": "dsh", "harness": "dsh", "session": "dsh",
         "task_role": "实现", "write_scope": "scope:branch"},
    ])
    plan_b = write_json(sc.state / "plan-b.json", [
        {"participant": "codex", "harness": "codex", "session": "codex",
         "task_role": "派工与合并", "write_scope": "scope:merge"},
        {"participant": "dsh", "harness": "dsh", "session": "dsh",
         "task_role": "隔离验证", "write_scope": "scope:readonly"},
    ])
    task_a = sc.cli("task", "create", "--title", "实现任务", "--plan", str(plan_a))["task"]["task_id"]
    task_b = sc.cli("task", "create", "--title", "验证任务", "--plan", str(plan_b),
                    "--allow-multiple")["task"]["task_id"]
    branch_a = sc.branch(task_a, "dsh")
    branch_b = sc.branch(task_b, "dsh")
    sc.check("同一会话绑定", branch_a["status"] is not None and branch_b["status"] is not None)
    status_a = sc.cli("status", "--task", task_a)["branches"]
    status_b = sc.cli("status", "--task", task_b)["branches"]
    a = next(item for item in status_a if item["role"] == "dsh")
    b = next(item for item in status_b if item["role"] == "dsh")
    sc.check("职责与准写范围随派工单切换",
             a["task_role"] == "实现" and b["task_role"] == "隔离验证"
             and a["write_scope"] != b["write_scope"],
             json.dumps([a, b], ensure_ascii=False))
    sc.check("职责切换不迁移会话",
             a["target"] == b["target"] and a["target"] is None)  # 未派发前均无 target
    sc.cli("dispatch", "--task", task_a, "--roles", "dsh")
    da = sc.branch(task_a, "dsh")
    # 严守停写保锁：同工作区 task_a 未停写前，task_b 派工被保锁；交回并经公开 stop-confirm 释放写权后，task_b 派发仍指向同一原会话
    sc.handback(task_a, "dsh")
    sc.cli("sim", "stopped", "--role", "dsh", "--task", task_a, "--attempt", "1")
    sc.cli("stop-confirm", "--task", task_a, "--role", "dsh", "--attempt", "1",
           "--evidence", "scenario15-stop", "--children-stopped",
           "--children-evidence", "scenario15-child-stop")
    sc.cli("dispatch", "--task", task_b, "--roles", "dsh")
    db = sc.branch(task_b, "dsh")
    sc.check("派发后仍指向同一原会话",
             da["target"]["session_id"] == db["target"]["session_id"],
             json.dumps([da["target"], db["target"]], ensure_ascii=False))
    return sc


def main() -> int:
    fixtures = make_fixtures()
    scenarios = [
        scenario_parallel_accept, scenario_context_roundtrip, scenario_auto_collect,
        scenario_duplicate_delivery, scenario_wrong_session, scenario_wrong_attempt,
        scenario_wrong_hash, scenario_timeout_unconfirmed, scenario_restart_recovery,
        scenario_queued_poll, scenario_invalid_roles, scenario_cancel_safety,
        scenario_snapshot_safety, scenario_four_participants, scenario_role_switch,
    ]
    summaries = []
    for builder in scenarios:
        sc = builder(fixtures)
        summary = sc.finish()
        summaries.append(summary)
        mark = "PASS" if summary["passed"] else "FAIL"
        print(f"{mark} {summary['scenario']} steps={summary['steps']} "
              f"asserts={len(summary['assertions'])}")
    write_json(ROOT / "summary.json", {"stamp": STAMP, "scenarios": summaries,
                                       "passed": all(s["passed"] for s in summaries)})
    passed = sum(1 for s in summaries if s["passed"])
    print(f"\n{passed}/{len(summaries)} 场景通过；日志：{ROOT}")
    return 0 if passed == len(summaries) else 1


if __name__ == "__main__":
    raise SystemExit(main())





