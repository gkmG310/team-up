from pathlib import Path
from datetime import datetime, timezone
import copy
import json
import os
import re
import shutil
import subprocess
import sys
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
URL = (ROOT / "index.html").as_uri()
EDGE = os.environ.get("SANYUAN_EDGE", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
NODE = os.environ.get("SANYUAN_NODE") or shutil.which("node") or shutil.which("node.cmd")
if not NODE:
    raise SystemExit("未找到 Node.js；请将 node 加入 PATH，或设置 SANYUAN_NODE。")
WIDTHS = (1120, 560, 420, 320, 210)
CANARIES = [
    "PRIVATE-MESSAGE-CANARY",
    "PRIVATE-REPLY-CANARY",
    "PRIVATE-RECEIPT-CANARY",
    "SESSION-PRIVATE-CANARY",
    "C:/PRIVATE-FIXTURE/DO-NOT-RENDER",
]
CASES = {
    "normal": "",
    "old_reply_before_message": "let m=d.messages.find(x=>x.id===\"Q-014\");m.sentAt=\"2026-11-18T14:32:12+08:00\";m.acknowledgedAt=\"2026-11-18T14:32:13+08:00\";m.dispatchReceipt.time=m.sentAt;m.deliveryReceipt.time=m.acknowledgedAt;",
    "unrelated_reply_binding": "d.agents.find(x=>x.id===\"kimi\").receipts[0].messageBinding.messageId=\"UNRELATED\";",
    "missing_dispatch_receipt": "delete d.messages.find(x=>x.id===\"Q-014\").dispatchReceipt;",
    "old_message_unrelated_new_acceptance": "let a=d.agents.find(x=>x.id===\"kimi\"),r=structuredClone(a.receipts[0]),v=structuredClone(a.acceptances[0]);r.id=\"R-K-10\";r.time=\"2026-11-18T14:32:15+08:00\";r.messageBinding.messageId=\"UNRELATED\";a.receipts.push(r);v.id=\"CA-K-10\";v.receiptId=r.id;v.acceptedAt=\"2026-11-18T14:32:17+08:00\";a.acceptances.push(v);",
    "receiver_wrong_source": "d.messages.find(x=>x.id===\"Q-014\").receiverReceiptLink.sourceRef=\"OTHER-SOURCE\";",
    "receiver_early": "d.agents.find(x=>x.id===\"dsh\").receipts.find(x=>x.id===\"R-D-09\").time=\"2026-11-18T14:31:00+08:00\";",
    "missing_receiver_link": "delete d.messages.find(x=>x.id===\"Q-014\").receiverReceiptLink;",
    "summary_early": "d.agents.find(x=>x.id===\"codex\").receipts.find(x=>x.id===\"R-C-09\").time=\"2026-11-18T14:32:05+08:00\";",
    "duplicate_agent": "let a=structuredClone(d.agents.find(x=>x.id===\"kimi\"));a.assignment.currentAttemptId=\"OTHER\";a.acceptances=[];d.agents.push(a);",
    "normalized_duplicate_agent": "let a=structuredClone(d.agents.find(x=>x.id===\"kimi\"));a.id=\"ｋｉｍｉ\";a.assignment.currentAttemptId=\"OTHER\";a.acceptances=[];d.agents.push(a);",
    "missing_current_attempt": "delete d.agents.find(x=>x.id===\"kimi\").assignment.currentAttemptId;",
    "duplicate_receipt_id": "let a=d.agents.find(x=>x.id===\"kimi\"),r=structuredClone(a.receipts[0]);r.time=\"2026-11-18T14:32:15+08:00\";a.receipts.push(r);",
    "empty_artifacts": "d.agents.find(x=>x.id===\"kimi\").receipts[0].artifacts=[];",
    "future_receipt": "let a=d.agents.find(x=>x.id===\"kimi\"),r=structuredClone(a.receipts[0]);r.id=\"FUTURE\";r.time=\"2026-11-18T14:33:00+08:00\";a.receipts.push(r);",
    "receipts_object": "d.agents.find(x=>x.id===\"kimi\").receipts={};",
    "response_evidence_object": "d.messages.find(x=>x.id===\"Q-014\").response.evidence={};",
    "stop_whitespace_ids": "let s=d.exceptions.find(x=>x.id===\"EX-D-05\").stop;s.host.eventId=\" \";s.subtasks[0].id=\" \";s.expectedSubtaskIds=[\" \"];s.subtasks[0].eventId=\"  \";s.pendingWritesEvidence.eventId=\"   \";",
    "stop_normalized_duplicate_event": "let s=d.exceptions.find(x=>x.id===\"EX-D-05\").stop;s.subtasks[0].eventId=\"  \"+s.host.eventId+\"  \";",
    "stop_missing_inventory": "delete d.exceptions.find(x=>x.id===\"EX-D-05\").stop.expectedSubtaskIds;",
    "stop_empty_inventory": "let s=d.exceptions.find(x=>x.id===\"EX-D-05\").stop;s.expectedSubtaskIds=[];s.subtasks=[];s.stoppedAt=s.host.stoppedAt;",
    "stop_wrong_scope": "d.exceptions.find(x=>x.id===\"EX-D-05\").stop.host.attemptId=\"OTHER\";",
    "stop_early_readback": "d.exceptions.find(x=>x.id===\"EX-D-05\").stop.pendingWritesEvidence.checkedAt=\"2026-11-18T14:25:59+08:00\";",
    "stop_missing_host": "delete d.exceptions.find(x=>x.id===\"EX-D-05\").stop.host;",
    "stop_readback_reused": "let s=d.exceptions.find(x=>x.id===\"EX-D-05\").stop;s.pendingWritesEvidence.eventId=s.host.eventId;",
    "stop_future_readback": "d.exceptions.find(x=>x.id===\"EX-D-05\").stop.pendingWritesEvidence.checkedAt=\"2026-11-18T14:33:00+08:00\";",
    "stop_nonzero_readback": "d.exceptions.find(x=>x.id===\"EX-D-05\").stop.pendingWritesEvidence.pendingWrites=1;",
    "missing_action_branch": "delete d.userActions[0].branch;",
    "missing_action_evidence": "delete d.userActions[0].evidence;",
    "hash_array": "let h=d.agents.find(x=>x.id===\"kimi\").receipts[0].receiptHash;h.actualSha256=[h.actualSha256];",
    "artifact_hash_array": "let a=d.agents.find(x=>x.id===\"kimi\").receipts[0].artifacts[0];a.sha256=[a.sha256];",
    "acceptance_hash_array": "let h=d.agents.find(x=>x.id===\"kimi\").acceptances[0].artifactHashes;h[\"focus-order\"]=[h[\"focus-order\"]];",
    "hash_missing": "d.agents.find(x=>x.id===\"kimi\").receipts[0].receiptHash.actualSha256=null;",
    "hash_mismatch": "d.agents.find(x=>x.id===\"kimi\").receipts[0].receiptHash.actualSha256=\"0\".repeat(64);",
    "whitespace_acceptance_id": "d.agents.find(x=>x.id===\"kimi\").acceptances[0].id=\" \";",
    "duplicate_acceptance_unproven": "let a=d.agents.find(x=>x.id===\"kimi\");a.acceptances.push(structuredClone(a.acceptances[0]));",
    "duplicate_acceptance_verified": "let a=d.agents.find(x=>x.id===\"kimi\");a.acceptances[0].sourceRef=\"SIM-CODEX\";a.acceptances[0].sourceVerified=true;a.acceptances.push(structuredClone(a.acceptances[0]));",
    "duplicate_acceptance_conflict": "let a=d.agents.find(x=>x.id===\"kimi\");a.acceptances[0].sourceRef=\"SIM-CODEX\";a.acceptances[0].sourceVerified=true;let v=structuredClone(a.acceptances[0]);v.artifactHashes[\"focus-order\"]=\"0\".repeat(64);a.acceptances.push(v);",
    "conflicting_current_acceptance": "let a=d.agents.find(x=>x.id===\"kimi\"),v=structuredClone(a.acceptances[0]);v.id=\"CA-CONFLICT\";v.artifactHashes[\"focus-order\"]=\"0\".repeat(64);a.acceptances.push(v);",
    "blocked_kimi": "d.agents.find(x=>x.id===\"kimi\").activity.state=\"blocked\";",
    "other_exception_type": "d.exceptions.find(x=>x.id===\"EX-D-02\").type=\"not-timeout\";",
    "new_return": "let a=d.agents.find(x=>x.id===\"kimi\"),r=structuredClone(a.receipts[0]);r.id=\"R-K-NEW\";r.time=\"2026-11-18T14:32:15+08:00\";a.receipts.push(r);",
    "equal_time_sequence": "let a=d.agents.find(x=>x.id===\"kimi\");a.receipts[0].sequence=1;let r=structuredClone(a.receipts[0]);r.id=\"SECOND\";r.sequence=2;a.receipts.push(r);",
    "equal_time_without_sequence": "let a=d.agents.find(x=>x.id===\"kimi\"),r=structuredClone(a.receipts[0]);r.id=\"SECOND\";a.receipts.push(r);",
    "duplicate_action": "d.userActions.push(structuredClone(d.userActions[0]));",
    "duplicate_exception": "d.exceptions.push(structuredClone(d.exceptions[0]));",
    "agents_null": "d.agents=null;",
    "action_member_null": "d.userActions[0]=null;",
    "message_member_null": "d.messages[0]=null;",
    "exception_member_null": "d.exceptions[0]=null;",
    "task_stage_null": "d.task.stage=null;",
    "messages_object": "d.messages={};",
    "actions_object": "d.userActions={};",
    "broadcast_missing_binding": "let m=d.messages.find(x=>x.id===\"Q-011\");m.to=\"kimi\";delete m.binding;delete m.dispatchReceipt;delete m.deliveryReceipt;",
    "long_snapshot_id": "d.source.snapshotId=\"S\".repeat(120);",
    "long_response_id": "d.messages.find(x=>x.id===\"Q-014\").response.deliveryReceiptId=\"R\".repeat(120);",
    "long_acceptance_id": "d.agents.find(x=>x.id===\"kimi\").acceptances[0].id=\"Z\".repeat(120);",
    "case_agent_null": "d.contractCases[0].agent=null;",
    "duplicate_case": "d.contractCases.push(structuredClone(d.contractCases[0]));",
    "extension_refs_null": "d.extensionScenario.participantRefs=null;",
    "extension_agents_object": "d.extensionScenario.agents={};",
}

INSPECT = r'''() => {
  const text = s => document.querySelector(s)?.innerText || '';
  const cards = [...document.querySelectorAll('#agent-progress .agent-card')].filter(e => (e.dataset.agent || '').normalize('NFKC').trim() === 'kimi');
  const keys = [...document.querySelectorAll('details')].map(e => e.dataset.detailKey);
  const message = text('#handoffs .message-card');
  return {
    mainCount: document.querySelectorAll('#agent-progress .agent-card').length,
    extraCount: document.querySelectorAll('#extension-scenario .agent-card').length,
    action: text('#user-actions .action-card'),
    actions: [...document.querySelectorAll('#user-actions .action-card')].map(e => e.innerText),
    mainCards: [...document.querySelectorAll('#agent-progress .agent-card')].map(e => ({status:e.querySelector('.agent-header .status-badge')?.innerText || '',text:e.innerText})),
    extensionWarning: text('#extension-scenario .empty-state'),
    extensionCards: [...document.querySelectorAll('.agent-card.is-extension')].map(e => ({header:e.querySelector('.agent-header')?.innerText || '',acceptance:e.querySelector('.acceptance-box')?.innerText || '',text:e.innerText,classes:e.className,acceptanceClasses:e.querySelector('.acceptance-box')?.className || '',artifacts:[...e.querySelectorAll('.artifact-state')].map(x=>x.innerText)})),
    cards: cards.map(e => ({status:e.querySelector('.agent-header .status-badge')?.innerText || '',text:e.innerText,artifacts:[...e.querySelectorAll('.artifact-state')].map(x=>x.innerText),proofs:[...e.querySelectorAll('.artifact-hash')].map(x=>x.innerText)})),
    message,
    messageSummary: text('#handoffs .message-card summary .status-badge'),
    messageCards: [...document.querySelectorAll('#handoffs .message-card')].map(e => ({summary:e.querySelector('summary .status-badge')?.innerText || '',text:e.innerText})),
    transportStatus: text('#handoffs .message-card .message-evidence-state .status-badge'),
    exceptionText: text('#exceptions'),
    receiverStep: message.includes('已收到证据'),
    summaryStep: message.includes('Codex 登记汇总'),
    stopUnknown: text('#exceptions .exception-card:nth-child(1)'),
    stopConfirmed: text('#exceptions .exception-card:nth-child(2)'),
    keysUnique: keys.every(Boolean) && new Set(keys).size === keys.length,
    laterSectionsPresent: !!document.querySelector('#agent-progress') && !!document.querySelector('#exceptions .exception-card'),
    emptyTask: document.body.innerText.includes('暂无任务'),
    sourceLabel: text('.synthetic-badge'),
    projectionIssue: document.body.innerText.includes('投影结构待核'),
    undelivered: document.body.innerText.includes('消息未确认送达'),
    fatal: document.querySelectorAll('.fatal-message').length,
    html: document.documentElement.outerHTML
  };
}'''


def injection(payload):
    return 'Object.defineProperty(window,"SANYUAN_SAMPLE",{configurable:true,set(_){Object.defineProperty(window,"SANYUAN_SAMPLE",{value:' + payload + ',writable:true,configurable:true})}})'


def mutation_script(mutation, fixture):
    payload = json.dumps(fixture, ensure_ascii=True, separators=(",", ":"))
    return 'Object.defineProperty(window,"SANYUAN_SAMPLE",{configurable:true,set(_){let d=' + payload + ';' + mutation + ';Object.defineProperty(window,"SANYUAN_SAMPLE",{value:d,writable:true,configurable:true})}})'


def main():
    report = {
        "contractVersion": "2.2.0",
        "contractStatus": "candidate-awaiting-dsh-confirmation",
        "dshConfirmation": "pending",
        "integrationApproved": False,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "mode": "file://, Playwright offline=true, Edge headless, CSS viewport only",
        "runtime": {"python": sys.executable, "node": NODE, "edge": EDGE, "nodeDiscovery": "SANYUAN_NODE or PATH"},
        "checks": [],
        "layouts": [],
        "sourceLayouts": [],
        "keyboard": [],
        "requests": [],
        "pageErrors": [],
        "consoleErrors": [],
        "screenshots": ["evidence-1120.png", "evidence-420.png", "evidence-four-cards.png", "evidence-fourth-blocked-420.png"],
        "repairDomEvidence": [],
    }

    def check(name, passed, expected, actual):
        report["checks"].append({"case": name, "expected": expected, "actual": actual, "pass": bool(passed)})

    def listen(page):
        page.on("request", lambda req: report["requests"].append(req.url))
        page.on("pageerror", lambda error: report["pageErrors"].append(str(error)))
        page.on("console", lambda msg: report["consoleErrors"].append(msg.text) if msg.type == "error" else None)

    fixture = json.loads((ROOT / "sample-scenario.json").read_text(encoding="utf-8"))
    sample_projection_script = "const fs=require('fs');const api=require(process.argv[1]);const doc=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));process.stdout.write(JSON.stringify(api.projectPublicSnapshot(doc)));"
    sample_projection = json.loads(subprocess.run([NODE, "-e", sample_projection_script, str(ROOT / "public-projection.js"), str(ROOT / "sample-scenario.json")], check=True, capture_output=True, text=True, encoding="utf-8").stdout)
    wrappers = {}
    for name in ("sample-data.js", "snapshot.js"):
        wrapper = (ROOT / name).read_text(encoding="utf-8")
        wrappers[name] = json.loads(wrapper.removeprefix("window.SANYUAN_SAMPLE = ").removesuffix(";\n"))
    check("sample-data.js parity", fixture == wrappers["sample-data.js"], "原始合成 JSON 与测试包装一致", {"equal": fixture == wrappers["sample-data.js"]})
    check("snapshot.js public parity", sample_projection == wrappers["snapshot.js"], "实际入口响应等于脱敏公开投影", {"equal": sample_projection == wrappers["snapshot.js"]})
    snapshot_encoded = json.dumps(wrappers["snapshot.js"], ensure_ascii=False)
    check("snapshot.js response sanitization", not re.search(r"[0-9a-fA-F]{64}", snapshot_encoded) and not any(key in snapshot_encoded for key in ("PRIVATE-MESSAGE-CANARY", "PRIVATE-REPLY-CANARY", "receiptHash", "artifactHashes", "sessionKey", "writeScope")), "实际 snapshot.js 不含完整哈希、正文 canary 或私有字段", None)
    check("snapshot titles are placeholders", wrappers["snapshot.js"]["task"]["title"] == "原会话任务（标题不展示）" and all(agent["sessionTitle"] == "原会话（标题不展示）" for agent in wrappers["snapshot.js"]["agents"]), "实际公开响应不透传任务或会话标题", None)
    check("candidate status", fixture["contractVersion"] == "2.2.0" and fixture["contractStatus"] == "candidate-awaiting-dsh-confirmation", "版本与候选状态明确", {"version": fixture["contractVersion"], "status": fixture["contractStatus"]})
    portable_sources = (ROOT / "self-check.py").read_text(encoding="utf-8") + (ROOT / "same-origin-check.py").read_text(encoding="utf-8")
    check("K08 portable Node discovery", not re.search(r"NODE\s*=\s*r?[\"'][A-Za-z]:", portable_sources) and 'shutil.which("node")' in portable_sources, "Node 由 SANYUAN_NODE 或 PATH 发现，不固定设计机器路径", {"node": NODE})

    projection_document = json.loads((ROOT / "projection-fixtures.json").read_text(encoding="utf-8"))
    fixtures = projection_document["fixtures"]
    check("fixture metadata", projection_document.get("testFixture") is True and projection_document.get("baseFixtureCount") == 32 and len(projection_document.get("repairCases", {})) == 7 and projection_document.get("adversarialFixtureCount") == 13 and len(projection_document.get("adversarialCases", [])) == 13 and len(fixtures) == 52 and all(item.get("source", {}).get("testFixture") is True for item in fixtures.values()), "保留 32 个基础夹具、7 个 K 系列主反例并新增 13 个相邻反例，全部显式 testFixture=true", {"count": len(fixtures), "repairCases": projection_document.get("repairCases"), "adversarialCases": projection_document.get("adversarialCases")})
    node_script = "const fs=require('fs');const api=require(process.argv[1]);const doc=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));const out={};for(const [k,v] of Object.entries(doc.fixtures))out[k]=api.projectPublicSnapshot(v);process.stdout.write(JSON.stringify(out));"
    projected = json.loads(subprocess.run([NODE, "-e", node_script, str(ROOT / "public-projection.js"), str(ROOT / "projection-fixtures.json")], check=True, capture_output=True, text=True, encoding="utf-8").stdout)
    for name, value in projected.items():
        encoded = json.dumps(value, ensure_ascii=False)
        leaked = [item for item in CANARIES if item in encoded]
        full_hash = bool(re.search(r"[0-9a-fA-F]{64}", encoded))
        windows_path = bool(re.search(r"[A-Za-z]:[\\/]", encoded))
        forbidden_keys = [key for key in ("receiptHash", "artifactHashes", "sessionKey", "writeScope") if f'"{key}"' in encoded]
        check(f"projection-static-{name}", not leaked and not full_hash and not windows_path and not forbidden_keys, "公开对象不含 canary、完整哈希、路径及私有字段", {"canaries": leaked, "fullHash": full_hash, "windowsPath": windows_path, "forbiddenKeys": forbidden_keys})
    check("projection preserves missing receipts", projected["projected_missing_receipts"]["agents"][2]["receipts"] is None, "缺回执列表保留 null 并记录问题", projected["projected_missing_receipts"]["projectionIssues"])
    check("projection preserves missing acceptances", projected["projected_missing_acceptances"]["agents"][2]["acceptances"] is None, "缺验收列表保留 null 并记录问题", projected["projected_missing_acceptances"]["projectionIssues"])
    invalid_ids = projected["projected_invalid_artifact_ids"]["agents"][2]["acceptances"][0]["artifactIds"]
    expected_artifact_id = projected["projected_invalid_artifact_ids"]["agents"][2]["receipts"][0]["artifacts"][0]["id"]
    check("projection preserves invalid artifact member", invalid_ids == [expected_artifact_id, None], "非法工件成员保留无效位置且公开 ID 为伪标识", invalid_ids)
    malformed = projected["k02_malformed_public_scalars"]
    malformed_issues = malformed["projectionIssues"]
    check("K02 scalar values fail closed", "round" not in malformed["task"] and "state" not in malformed["messages"][0] and "acknowledgedAt" not in malformed["messages"][0] and all(path in malformed_issues for path in ("task.round", "messages[0].state", "messages[0].acknowledgedAt")), "非法数值、枚举和时间被丢弃并记录固定脱敏路径", {"task": malformed["task"], "message": malformed["messages"][0], "issues": malformed_issues})
    invalid_extension = projected["k05_invalid_extension_member"]["extensionScenario"]
    check("K05 invalid extension member preserved", len(invalid_extension["agents"]) == 1 and invalid_extension["agents"][0] is None and "extensionScenario.agents[0]" in projected["k05_invalid_extension_member"]["projectionIssues"], "非法扩展成员保留 null 占位与局部结构问题", invalid_extension)
    issue_injection = projected["k02_projection_issue_injection"]
    check("K02 projection issues are data-only paths", issue_injection["projectionIssues"] == ["projectionIssues", "messages[0].state"], "外部问题字符串不能回显哈希、canary 或原始引用；合法字段路径保留", issue_injection["projectionIssues"])
    contextual = projected["k02_contextual_enum_misuse"]
    contextual_paths = ("agents[0].activity.state", "messages[0].state", "exceptions[0].type", "exceptions[1].stop.state")
    check("K02 enums are contextual", all(path in contextual["projectionIssues"] for path in contextual_paths) and "state" not in contextual["agents"][0]["activity"] and "state" not in contextual["messages"][0] and "type" not in contextual["exceptions"][0] and "state" not in contextual["exceptions"][1]["stop"], "同名枚举按所在结构校验并失败关闭", {"issues": contextual["projectionIssues"], "activity": contextual["agents"][0]["activity"], "message": contextual["messages"][0], "exception": contextual["exceptions"][0]})
    nested_invalid = projected["k02_nested_invalid_structures"]
    check("K02 nested structures retain issues", all(path in nested_invalid["projectionIssues"] for path in ("userActions[0].cancelEvidence", "agents[0].activity")), "非法嵌套对象不得静默省略且二次投影保留问题", nested_invalid["projectionIssues"])
    source_script = "const fs=require('fs'),api=require(process.argv[1]),doc=JSON.parse(fs.readFileSync(process.argv[2],'utf8')),raw=doc.fixtures.projected_verified;raw.source.kind='returned';process.stdout.write(JSON.stringify(api.projectPublicSnapshot(raw)));"
    source_misuse = json.loads(subprocess.run([NODE, "-e", source_script, str(ROOT / "public-projection.js"), str(ROOT / "projection-fixtures.json")], check=True, capture_output=True, text=True, encoding="utf-8").stdout)
    check("K02 source enum is contextual", "kind" not in source_misuse["source"] and "source.kind" in source_misuse["projectionIssues"], "来源枚举不得借用回执枚举", {"source": source_misuse["source"], "issues": source_misuse["projectionIssues"]})
    positive_stop = projected["projected_verified"]["exceptions"][1]["stop"]
    positive_dsh = next(agent for agent in projected["projected_verified"]["agents"] if agent["id"] == "dsh")
    check("K03 stop evidence includes session scope", positive_stop["scope"]["sessionRef"] == positive_dsh["sessionRef"] and positive_stop["host"]["sessionRef"] == positive_dsh["sessionRef"] and all(item["sessionRef"] == positive_dsh["sessionRef"] for item in positive_stop["subtasks"]) and positive_stop["pendingWritesEvidence"]["sessionRef"] == positive_dsh["sessionRef"], "宿主、子任务和回读均绑定目标会话", positive_stop)
    duplicate_native = projected["k04_duplicate_native_identity"]["agents"]
    check("K04 native aliases retain duplicate relation", duplicate_native[2]["hostRef"] == duplicate_native[3]["hostRef"] and duplicate_native[2]["sessionRef"] == duplicate_native[3]["sessionRef"] and duplicate_native[2]["id"] != duplicate_native[3]["id"], "不同布局 ID 的相同宿主/会话组合可被判重", {"left": duplicate_native[2], "right": duplicate_native[3]})
    invalid_subtasks = projected["projected_invalid_subtask_list"]["exceptions"][1]["stop"]["expectedSubtaskIds"]
    expected_subtask_id = projected["projected_invalid_subtask_list"]["exceptions"][1]["stop"]["subtasks"][0]["id"]
    check("projection preserves invalid subtask member", invalid_subtasks == [expected_subtask_id, None], "非法子任务成员保留无效位置且公开 ID 为伪标识", invalid_subtasks)
    projected_input = ROOT / "_projected-twice-input.json"
    projected_input.write_text(json.dumps(projected, ensure_ascii=False), encoding="utf-8")
    try:
        projected_twice = json.loads(subprocess.run([NODE, "-e", "const fs=require('fs');const api=require(process.argv[1]);const doc=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));const out={};for(const [k,v] of Object.entries(doc))out[k]=api.projectPublicSnapshot(v);process.stdout.write(JSON.stringify(out));", str(ROOT / "public-projection.js"), str(projected_input)], check=True, capture_output=True, text=True, encoding="utf-8").stdout)
    finally:
        projected_input.unlink(missing_ok=True)
    check("projection issue idempotency", all(projected_twice[name]["projectionIssues"] == value["projectionIssues"] for name, value in projected.items()), "二次投影保留全部结构问题且不新增清洗", {name: {"first": value["projectionIssues"], "second": projected_twice[name]["projectionIssues"]} for name, value in projected.items() if projected_twice[name]["projectionIssues"] != value["projectionIssues"]})
    check("projection full object idempotency", all(projected_twice[name] == value for name, value in projected.items()), "52 个夹具经 JSON 往返后二次投影的完整公开对象不变", [name for name, value in projected.items() if projected_twice[name] != value])
    harness_script = "const fs=require('fs'),api=require(process.argv[1]),doc=JSON.parse(fs.readFileSync(process.argv[2],'utf8')),raw=structuredClone(doc.fixtures.projected_verified);delete raw.agents.find(x=>x.id==='dsh').harness;const a=JSON.parse(JSON.stringify(api.projectPublicSnapshot(raw))),b=JSON.parse(JSON.stringify(api.projectPublicSnapshot(a)));process.stdout.write(JSON.stringify({a,b}));"
    harness_roundtrip = json.loads(subprocess.run([NODE, "-e", harness_script, str(ROOT / "public-projection.js"), str(ROOT / "projection-fixtures.json")], check=True, capture_output=True, text=True, encoding="utf-8").stdout)
    check("optional harness full roundtrip", harness_roundtrip["a"] == harness_roundtrip["b"] and harness_roundtrip["a"]["projectionIssues"] == harness_roundtrip["b"]["projectionIssues"], "缺可选 harness 时完整对象及问题列表均保持幂等", {"first": harness_roundtrip["a"]["projectionIssues"], "second": harness_roundtrip["b"]["projectionIssues"]})
    null_member_script = "const fs=require('fs'),api=require(process.argv[1]),doc=JSON.parse(fs.readFileSync(process.argv[2],'utf8')),out={};for(const key of ['agents','userActions','messages','exceptions','contractCases']){const raw=structuredClone(doc.fixtures.projected_verified);raw[key]=[null];const first=api.projectPublicSnapshot(raw),second=api.projectPublicSnapshot(JSON.parse(JSON.stringify(first)));out[key]={member:first[key][0],first:first.projectionIssues,second:second.projectionIssues};}process.stdout.write(JSON.stringify(out));"
    null_members = json.loads(subprocess.run([NODE, "-e", null_member_script, str(ROOT / "public-projection.js"), str(ROOT / "projection-fixtures.json")], check=True, capture_output=True, text=True, encoding="utf-8").stdout)
    check("K02 null member projection idempotency", all(value["member"] is None and value["first"] == [f"{name}[0]"] and value["second"] == value["first"] for name, value in null_members.items()), "五类非法顶层成员保留 null，二次投影不新增字段问题", null_members)
    bounded_list_script = "const fs=require('fs'),api=require(process.argv[1]),doc=JSON.parse(fs.readFileSync(process.argv[2],'utf8')),raw=structuredClone(doc.fixtures.projected_verified);raw.userActions=Array.from({length:10000},(_,i)=>({id:'A'+i,type:'notice'}));raw.userActions.push(null);const first=api.projectPublicSnapshot(raw),second=api.projectPublicSnapshot(JSON.parse(JSON.stringify(first)));process.stdout.write(JSON.stringify({length:first.userActions.length,first:first.projectionIssues,second:second.projectionIssues}));"
    bounded_list = json.loads(subprocess.run([NODE, "-e", bounded_list_script, str(ROOT / "public-projection.js"), str(ROOT / "projection-fixtures.json")], check=True, capture_output=True, text=True, encoding="utf-8").stdout)
    check("K02 bounded list projection idempotency", bounded_list["length"] == 10000 and bounded_list["first"] == ["userActions"] and bounded_list["second"] == bounded_list["first"], "超过 10000 项统一截断并记录列表问题，不产生五位下标或二次投影新增问题", bounded_list)

    def assert_projection(name, state, errors):
        common = not errors and not state["fatal"] and state["keysUnique"] and state["sourceLabel"] == "测试夹具 · 模拟真实来源 · 未连接" and not any(item in state["html"] for item in CANARIES) and not re.search(r"[0-9a-fA-F]{64}", state["html"])
        check(f"fixture-{name}:render", common, "无异常、来源标识正确、DOM 无敏感 canary/完整哈希", {"errors": errors, "fatal": state["fatal"], "source": state["sourceLabel"]})
        status = state["cards"][0]["status"] if state["cards"] else ""
        if name == "empty_initialized":
            ok = state["mainCount"] == 0 and state["emptyTask"]
            expected = "空任务与空参与者"
        elif name == "cancel_without_branch":
            ok = state["mainCount"] == 3 and "取消请求与停写待核" in state["action"]
            expected = "无 branch 取消待办可读且待核"
        elif name == "native_legacy_shape":
            ok = status == "待核" and state["undelivered"]
            expected = "旧投影缺证据降级"
        elif name == "fourth_blocked":
            ok = state["mainCount"] == 4 and "阻塞" in state["html"] and "合成扩展端" in state["html"]
            expected = "第四合成端阻塞且不进入真实试点"
        elif name == "message_pending":
            ok = state["messageSummary"] == "待核" and state["undelivered"]
            expected = "消息与送达证据待核"
        elif name == "projected_verified":
            ok = status == "已验收" and state["messageSummary"] == "已验收" and state["receiverStep"] and state["summaryStep"] and not state["projectionIssue"]
            expected = "完整公开证据可验收，收证与汇总绑定有效"
        elif name == "projected_unreadable":
            ok = status == "待核"
            expected = "当前不可读使验收待核"
        elif name == "projected_registered_current_unreadable":
            proofs = [item for card in state["cards"] for item in card["proofs"]]
            ok = status == "待核" and any("登记摘要：已核" in item and "当前实算：不可读" in item for item in proofs)
            expected = "登记已核与当前不可读分别展示"
        elif name in ("projected_missing_receipts", "projected_missing_acceptances", "projected_invalid_artifact_ids", "projected_missing_artifact_ids"):
            ok = status == "待核" and state["projectionIssue"]
            expected = "缺失/非法证据列表待核且有结构提醒"
        elif name == "projected_invalid_subtask_list":
            ok = "停写证据待核" in state["stopConfirmed"] and "宿主及子任务已确认停写" not in state["stopConfirmed"] and state["projectionIssue"]
            expected = "非法子任务列表不得确认停写"
        elif name == "receiver_receipt_before_message":
            ok = state["messageSummary"] == "待核" and "已送达" in state["message"] and not state["receiverStep"]
            expected = "传输可送达，旧交回/收证不得串接"
        elif name == "receiver_receipt_wrong_message":
            ok = state["messageSummary"] == "已验收" and not state["receiverStep"] and not state["summaryStep"]
            expected = "错消息收证不进入时间线，汇总不得越过未确认的收证"
        elif name == "summary_receipt_wrong_acceptance":
            ok = state["messageSummary"] == "已验收" and state["receiverStep"] and not state["summaryStep"]
            expected = "错验收汇总不进入时间线"
        elif name == "cancel_confirmed":
            ok = "停写证据已核 · 待 Codex 确认取消" in state["action"] and "当前任务/宿主/会话/尝试：匹配" in state["action"]
            expected = "有效停写只进入待 Codex 确认取消"
        elif name == "cancel_wrong_task_scope":
            ok = "取消请求与停写待核" in state["action"] and "停写证据已核" not in state["action"]
            expected = "旧任务作用域不得确认当前取消"
        elif name == "projected_failed_returned":
            ok = status == "待核" and state["messageSummary"] == "待核" and "批准合并" not in state["action"]
            expected = "失败回执不得验收或合并"
        elif name == "cancel_request_reuses_host_event":
            ok = "停写证据已核" not in state["action"] and "待核" in state["action"]
            expected = "取消请求不得复用停写或回读事件 ID"
        elif name == "projected_response_receipt_missing":
            ok = state["messageSummary"] == "待核" and "暂无异常样例" not in state["exceptionText"] and "异常回执待核" in state["exceptionText"]
            expected = "回复回执待核必须进入异常聚合"
        elif name == "projection_idempotent_invalid":
            ok = state["projectionIssue"] and state["mainCount"] == 0
            expected = "非法容器经二次投影仍有结构提醒"
        elif name == "prototype_agent_id":
            ok = state["mainCount"] == 3
            expected = "原型键参与者 ID 不导致页面崩溃"
        elif name == "invalid_receipt_kind":
            ok = status == "待核" and state["projectionIssue"]
            expected = "未知回执类型不得按进度回执处理"
        elif name == "duplicate_message":
            ok = state["messageSummary"] == "身份待核" and len(state["messageCards"]) == 3
            expected = "重复消息身份待核且详情键唯一"
        elif name == "long_public_ids":
            ok = state["mainCount"] == 3
            expected = "长公开标识保持可渲染"
        elif name == "projected_unknown_returned_state":
            ok = status == "待核" and state["messageSummary"] == "待核" and "批准合并" not in state["action"]
            expected = "任意未知非空回执状态均不得验收或合并"
        elif name == "fourth_string_extension_flag":
            ok = "非试点布局端" in state["action"] and "批准合并" not in state["action"] and state["projectionIssue"]
            expected = "非布尔扩展标记记录结构问题且不可合并"
        elif name == "private_and_embedded_hash_ids":
            ok = status == "待核" and state["messageSummary"] == "待核"
            expected = "私有编号不透传，嵌入哈希的编号无效"
        elif name == "projected_object_returned_state":
            ok = status == "待核" and state["messageSummary"] == "待核" and "批准合并" not in state["action"]
            expected = "非标量回执状态不得省略后沿用验收"
        elif name == "private_extension_id":
            ok = state["mainCount"] == 4
            expected = "扩展场景原始编号不透传"
        elif name == "k01_non_independent_transport":
            ok = state["messageSummary"] in ("待核", "身份待核") and state["transportStatus"] == "待核" and not state["receiverStep"] and not state["summaryStep"]
            expected = "派工与送达回执共用事件 ID 时整条消息证据待核"
        elif name == "k02_malformed_public_scalars":
            ok = state["projectionIssue"] and state["messageSummary"] == "待核" and not state["fatal"]
            expected = "非法公开标量记录问题且消息不得沿用送达/验收"
        elif name == "k03_timeout_foreign_scope":
            ok = "停写证据待核" in state["stopConfirmed"] and "宿主及子任务已确认停写" not in state["stopConfirmed"]
            expected = "整组外来超时证据不得确认当前任务停写"
        elif name == "k04_duplicate_native_identity":
            duplicates = state["mainCards"][2:]
            ok = state["mainCount"] == 4 and len(duplicates) == 2 and all(card["status"] == "身份待核" for card in duplicates) and "身份待核" in state["action"] and state["messageSummary"] == "身份待核" and "批准合并" not in state["action"] and state["keysUnique"]
            expected = "相同宿主/会话的布局复制卡与关联操作全部身份待核"
        elif name == "k05_invalid_extension_member":
            ok = state["extraCount"] == 4 and "扩展场景列表结构待核" in state["extensionWarning"] and "非法成员保留局部提示" in state["extensionWarning"] and state["extensionCards"][-1]["header"].endswith("身份待核")
            expected = "非法扩展成员保留占位和局部待核，不显示合法子集"
        elif name in ("k06_extension_acceptance_not_applicable", "fourth_accepted_cannot_merge"):
            extension = state["extensionCards"]
            ok = len(extension) == 1 and all("验收不适用" in card["header"] and "已验收" not in card["text"] and "不适用" in card["acceptance"] and "status-codex-accepted" not in card["classes"] and "is-accepted" not in card["acceptanceClasses"] and all(value == "验收不适用" for value in card["artifacts"]) for card in extension) and "非试点布局端" in state["action"] and "批准合并" not in state["action"]
            expected = "扩展端整卡、工件与 CSS 状态均为验收不适用并继续锁定合并"
        elif name == "k07_duplicate_cancel_id":
            ok = len(state["actions"]) == 2 and all("取消待办身份待核" in action and "停写证据已核" not in action for action in state["actions"]) and state["keysUnique"]
            expected = "重复取消待办全部身份待核，不重复确认停写"
        elif name == "k01_cross_message_event_reuse":
            ok = len(state["messageCards"]) == 2 and all(card["summary"] == "身份待核" and "已送达" not in card["text"] for card in state["messageCards"])
            expected = "跨消息复用派工或送达事件 ID 时两条消息均身份待核"
        elif name == "k01_invalid_legacy_link_ids":
            ok = state["projectionIssue"] and state["messageSummary"] == "已验收" and not state["receiverStep"] and not state["summaryStep"]
            expected = "非法旧收证和汇总 ID 不得被清洗成缺省后绕过链接校验"
        elif name in ("k03_cross_session_timeout_reuse", "k03_cross_session_cancel_reuse"):
            ok = ("停写证据待核" in state["stopConfirmed"] and "宿主及子任务已确认停写" not in state["stopConfirmed"]) if name.endswith("timeout_reuse") else ("停写证据已核" not in state["action"] and "取消请求与停写待核" in state["action"])
            expected = "同宿主不同会话不得复用超时或取消停写证据"
        elif name == "k04_duplicate_sender_identity":
            ok = state["mainCount"] == 4 and state["mainCards"][1]["status"] == "身份待核" and state["mainCards"][3]["status"] == "身份待核" and state["messageSummary"] == "身份待核" and not state["receiverStep"] and not state["summaryStep"]
            expected = "重复发送端使消息、收证和汇总全链路身份待核"
        elif name == "k04_unknown_sender":
            ok = state["messageSummary"] == "身份待核" and not state["receiverStep"] and not state["summaryStep"]
            expected = "未知发送端不得显示送达、验收、收证或汇总"
        elif name == "k05_unresolved_extension_ref":
            ok = state["extraCount"] == 3 and "扩展场景列表结构待核" in state["extensionWarning"] and len(state["extensionCards"]) == 1 and state["extensionCards"][0]["header"].endswith("身份待核") and state["projectionIssue"]
            expected = "无法解析的扩展引用保留占位与局部待核"
        elif name == "k05_invalid_extension_container":
            ok = state["extraCount"] == 0 and "扩展场景列表结构待核" in state["extensionWarning"] and state["projectionIssue"]
            expected = "非法公开扩展容器保留局部结构提醒"
        elif name == "k02_projection_issue_injection":
            ok = state["projectionIssue"] and state["messageSummary"] == "已验收"
            expected = "问题通道仅保留固定路径，不泄漏注入值或破坏正对照"
        elif name == "k02_contextual_enum_misuse":
            ok = state["projectionIssue"] and state["messageSummary"] == "待核" and "异常类型待核" in state["exceptionText"]
            expected = "非法上下文枚举记录问题并失败关闭"
        elif name == "k02_nested_invalid_structures":
            ok = state["projectionIssue"] and "待核" in state["action"] and "停写证据已核" not in state["action"]
            expected = "非法嵌套对象保留问题并局部待核"
        elif name == "k07_reused_cancel_request_event":
            ok = len(state["actions"]) == 2 and all("取消待办身份待核" in action and "停写证据已核" not in action for action in state["actions"])
            expected = "不同待办复用同一取消请求事件时全部待核"
        elif name == "historical_failed_return_does_not_poison_current":
            ok = status == "已验收" and state["messageSummary"] == "已验收" and state["receiverStep"] and state["summaryStep"] and "历史回执待核 · 不影响当前尝试" in state["exceptionText"] and "EX-AUTO-RECEIPT-2-1" not in state["exceptionText"] and "当前交回回执标记为失败" not in state["html"]
            expected = "旧尝试失败只保留明确历史作用域的问题，不污染当前验收或重复生成当前异常"
        else:
            ok = False
            expected = "未定义夹具断言"
        check(f"fixture-{name}:semantics", ok, expected, {"status": status, "action": state["action"], "messageSummary": state["messageSummary"], "receiverStep": state["receiverStep"], "summaryStep": state["summaryStep"], "stop": state["stopConfirmed"], "projectionIssue": state["projectionIssue"]})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=EDGE, headless=True, args=["--disable-background-networking", "--no-first-run"])
        report["browserVersion"] = browser.version
        for name, mutation in CASES.items():
            context = browser.new_context(viewport={"width": 1120, "height": 800}, offline=True, device_scale_factor=1)
            page = context.new_page()
            listen(page)
            local_errors = []
            page.on("pageerror", lambda error: local_errors.append(str(error)))
            page.add_init_script(script=mutation_script(mutation, fixture))
            page.goto(URL, wait_until="load")
            page.evaluate("document.querySelectorAll('details').forEach(x => x.open = true)")
            state = page.evaluate(INSPECT)
            cards = state["cards"]
            status = cards[0]["status"] if cards else ""
            branch = cards[0]["text"] if cards else ""
            action = state["action"]
            message = state["message"]
            extra = state["stopConfirmed"]
            check(name + ":渲染", not local_errors and state["laterSectionsPresent"] and not state["fatal"], "无页面异常，后续区域保留", {"errors": local_errors, "fatal": state["fatal"]})
            if name == "normal":
                ok = state["mainCount"] == 3 and state["extraCount"] == 4 and all(x in branch for x in ("已交回", "已验收", "CA-K-09")) and state["messageSummary"] == "已验收" and state["receiverStep"] and state["summaryStep"] and "待审批" in action and "宿主及子任务已确认停写" in extra
                check(name + ":正对照", ok, "三卡四卡；交回/验收、消息收证/汇总、待审批和停写正对照", state)
            elif name == "old_reply_before_message":
                ok = state["messageSummary"] == "待核" and "已送达" in message and "回复回执待核" in message and "Codex 待核" in message and "CA-K-09" not in message and not state["receiverStep"]
                check(name + ":时序", ok, "传输已送达，交回/验收/收证不串接", {"summary": state["messageSummary"], "message": message})
            elif name in ("unrelated_reply_binding", "missing_dispatch_receipt"):
                transport_ok = name != "missing_dispatch_receipt" or state["transportStatus"] == "待核"
                check(name + ":绑定", state["messageSummary"] in ("待核", "身份待核") and transport_ok and "CA-K-09" not in message, "无逐消息绑定不得继承送达或验收", {"summary": state["messageSummary"], "transport": state["transportStatus"], "message": message})
            elif name == "old_message_unrelated_new_acceptance":
                check(name + ":旧消息", state["messageSummary"] != "已验收" and "CA-K-10" not in message, "旧消息不能继承新回执验收", {"summary": state["messageSummary"], "message": message})
            elif name in ("receiver_wrong_source", "receiver_early", "missing_receiver_link"):
                check(name + ":收证", state["messageSummary"] == "已验收" and not state["receiverStep"] and not state["summaryStep"], "来源、时间或链接不符时不显示收证和后续汇总", {"summary": state["messageSummary"], "receiverStep": state["receiverStep"], "summaryStep": state["summaryStep"]})
            elif name == "summary_early":
                check(name + ":汇总", state["messageSummary"] == "已验收" and not state["summaryStep"], "汇总早于验收时不进入时间线", {"summary": state["messageSummary"], "summaryStep": state["summaryStep"]})
            elif name in ("duplicate_agent", "normalized_duplicate_agent"):
                ok = len(cards) == 2 and all(c["status"] == "身份待核" and all(v == "身份待核" for v in c["artifacts"]) for c in cards) and "身份待核" in action and "批准合并" not in action and state["messageSummary"] == "身份待核" and state["keysUnique"]
                check(name + ":身份", ok, "重复身份全链路待核且详情键唯一", {"cards": cards, "action": action, "messageSummary": state["messageSummary"], "keysUnique": state["keysUnique"]})
            elif name in ("missing_current_attempt", "duplicate_receipt_id", "empty_artifacts", "future_receipt", "receipts_object"):
                check(name + ":回执边界", status == "待核" and "批准合并" not in action, "缺尝试、重复/未来回执、空工件或非法列表待核", {"status": status, "action": action})
            elif name == "response_evidence_object":
                check(name + ":证据类型", state["messageSummary"] == "已验收", "非法可选证据类型不崩溃且不伪造条目", state["messageSummary"])
            elif name.startswith("stop_"):
                valid = name == "stop_empty_inventory"
                ok = ("宿主及子任务已确认停写" in extra) if valid else ("停写证据待核" in extra and "宿主及子任务已确认停写" not in extra)
                check(name + ":停写", ok, "仅明确完整清单和独立证据可确认停写", extra)
            elif name in ("missing_action_branch", "missing_action_evidence"):
                check(name + ":缺字段", "待核" in action and "批准合并" not in action, "待办待核并锁定，其他区域正常", action)
            elif name in ("hash_array", "artifact_hash_array", "acceptance_hash_array", "hash_missing"):
                ok = status == "待核" and "待核" in action and "批准合并" not in action and "哈希不匹配" not in branch
                check(name + ":哈希类型", ok, "非法/缺失哈希待核，不伪称不匹配", {"card": branch, "action": action})
            elif name == "hash_mismatch":
                check(name + ":真实比较", status == "待核" and "哈希不匹配" in branch, "两个合法字符串不同才显示不匹配", branch)
            elif name in ("whitespace_acceptance_id", "duplicate_acceptance_unproven", "duplicate_acceptance_conflict", "conflicting_current_acceptance"):
                check(name + ":验收ID", status == "待核" and "批准合并" not in action, "空白、重复或冲突验收待核", {"card": branch, "action": action})
            elif name == "duplicate_acceptance_verified":
                check(name + ":幂等", status == "已验收" and "待审批" in action, "合成的同来源已验证同内容可去重", {"card": branch, "action": action})
            elif name == "blocked_kimi":
                check(name + ":锁定", "阻塞" in action and "仅合并当前尝试" not in action and "批准合并" not in action, "阻塞时隐藏旧合并提示", action)
            elif name == "other_exception_type":
                check(name + ":未知异常", "异常类型待核" in state["stopUnknown"] and "超时，停写待确认" not in state["stopUnknown"], "未知类型不称超时", state["stopUnknown"])
            elif name in ("new_return", "equal_time_sequence"):
                check(name + ":新交回", "待重新验收" in branch and "批准合并" not in action, "新交回或更高序号使旧验收失效", {"card": branch, "action": action})
            elif name == "equal_time_without_sequence":
                check(name + ":顺序", status == "待核" and "批准合并" not in action, "同时间缺序号不得选最新", {"card": branch, "action": action})
            elif name in ("duplicate_action", "duplicate_exception"):
                check(name + ":详情键", state["keysUnique"], "重复待办/异常 ID 使用位置降级键", state["keysUnique"])
            elif name in ("agents_null", "messages_object", "actions_object"):
                check(name + ":非法容器", "结构待核" in state["html"], "非法容器显示结构待核而非正常空态", state["html"][:500])
            elif name in ("action_member_null", "message_member_null", "exception_member_null", "task_stage_null", "case_agent_null"):
                check(name + ":非法成员", not state["fatal"] and state["laterSectionsPresent"], "非法成员不中断后续区域", {"fatal": state["fatal"], "later": state["laterSectionsPresent"]})
            elif name == "duplicate_case":
                check(name + ":详情键", state["keysUnique"], "重复边界样例 ID 使用位置降级键", state["keysUnique"])
            elif name in ("extension_refs_null", "extension_agents_object"):
                check(name + ":扩展结构", "扩展场景列表结构待核" in state["html"], "非法扩展列表不得静默清洗为合法子集", state["extraCount"])
            elif name == "broadcast_missing_binding":
                target = state["messageCards"][1]
                check(name + ":送达", target["summary"] == "待核" and "已送达" not in target["text"], "非公开消息无绑定也不得仅凭时间称已送达", target)
            elif name in ("long_snapshot_id", "long_response_id", "long_acceptance_id"):
                check(name + ":长标识", not state["fatal"], "长标识不中断渲染", {"fatal": state["fatal"]})
            context.close()

        for name, fixture_value in fixtures.items():
            context = browser.new_context(viewport={"width": 420, "height": 800}, offline=True, device_scale_factor=1)
            page = context.new_page()
            listen(page)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            payload = json.dumps(fixture_value, ensure_ascii=True, separators=(",", ":"))
            page.add_init_script(script=injection(payload))
            page.goto(URL, wait_until="load")
            page.evaluate("document.querySelectorAll('details').forEach(x => x.open = true)")
            state = page.evaluate(INSPECT)
            assert_projection(name, state, errors)
            if name.startswith("k0"):
                evidence_dir = ROOT / "repair-dom"
                evidence_dir.mkdir(exist_ok=True)
                relative = f"repair-dom/{name}.html"
                (ROOT / relative).write_text(state["html"], encoding="utf-8")
                report["repairDomEvidence"].append(relative)
            context.close()

        for width in WIDTHS:
            context = browser.new_context(viewport={"width": width, "height": 800}, offline=True, device_scale_factor=1)
            page = context.new_page()
            listen(page)
            page.goto(URL, wait_until="load")
            if width in (1120, 420):
                page.screenshot(path=str(ROOT / f"evidence-{width}.png"))
            if width == 1120:
                page.set_viewport_size({"width": 1120, "height": 1650})
                page.evaluate("document.documentElement.style.scrollBehavior='auto';document.getElementById('extension-scenario').scrollIntoView({block:'start'})")
                page.screenshot(path=str(ROOT / "evidence-four-cards.png"))
                page.set_viewport_size({"width": 1120, "height": 800})
                page.evaluate("window.scrollTo(0,0)")
            page.locator("#toggle-details").click()
            layout = page.evaluate("() => { const d=document.documentElement,m=document.querySelector('#handoffs .message-card'); return {width:innerWidth,clientWidth:d.clientWidth,scrollWidth:d.scrollWidth,main:document.querySelectorAll('#agent-progress .agent-card').length,extra:document.querySelectorAll('#extension-scenario .agent-card').length,details:document.querySelectorAll('details').length,open:document.querySelectorAll('details[open]').length,kimi:document.querySelector('#agent-progress .agent-card[data-agent=\"kimi\"] .agent-header .status-badge')?.innerText || '',messageStatus:m?.querySelector('summary .status-badge')?.innerText || '',receiverStep:m?.innerText.includes('已收到证据') || false,summaryStep:m?.innerText.includes('Codex 登记汇总') || false}; }")
            page.evaluate("window.scrollTo(0,Math.floor(document.documentElement.scrollHeight/2))")
            badge = page.locator(".synthetic-badge").evaluate("e=>{const r=e.getBoundingClientRect(),hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);return {text:e.innerText,visible:r.top>=0&&r.bottom<=innerHeight&&r.left>=0&&r.right<=innerWidth,hit:hit===e||e.contains(hit)};}")
            layout["badge"] = badge
            report["layouts"].append(layout)
            check(f"layout-{width}", layout["scrollWidth"] <= layout["clientWidth"] and layout["main"] == 3 and layout["extra"] == 4 and layout["kimi"] == "已验收" and layout["messageStatus"] == "已验收" and layout["receiverStep"] and layout["summaryStep"] and layout["open"] == layout["details"] and badge["visible"] and badge["hit"] and badge["text"] == "合成演示 · 未连接原会话", "实际公开快照三卡、四卡及消息送达/交回/验收/收证/汇总完整，五档无横向溢出", layout)
            if width == 1120:
                page.goto(URL, wait_until="load")
                page.keyboard.press("Tab")
                skip = page.locator(".skip-link").evaluate("e=>({focused:document.activeElement===e,outline:getComputedStyle(e).outlineStyle,outlineWidth:getComputedStyle(e).outlineWidth,transform:getComputedStyle(e).transform})")
                page.keyboard.press("Enter")
                destination = page.evaluate("({active:document.activeElement.id,hash:location.hash})")
                result = {"width": width, "key": "Tab+Enter", "skip": skip, "destination": destination}
                report["keyboard"].append(result)
                check("keyboard-skip-link", skip["focused"] and skip["outline"] != "none" and skip["outlineWidth"] != "0px" and destination["active"] == "main" and destination["hash"] == "#main", "首 Tab 显示有焦点轮廓的跳转链接，Enter 进入 main", result)
            summary = page.locator('#extension-scenario .agent-card.is-extension summary').first
            summary.scroll_into_view_if_needed()
            summary.focus()
            for key in ("Enter", "Space"):
                before = summary.evaluate("e=>({open:e.parentElement.open,focused:document.activeElement===e})")
                page.keyboard.press(key)
                page.wait_for_timeout(80)
                after = summary.evaluate("e=>{const r=e.getBoundingClientRect(),h=document.querySelector('.app-header').getBoundingClientRect();return {open:e.parentElement.open,focused:document.activeElement===e,visible:r.top>=h.bottom&&r.bottom<=innerHeight};}")
                result = {"width": width, "key": key, "before": before, "after": after}
                report["keyboard"].append(result)
                check(f"keyboard-{width}-{key}", after["open"] != before["open"] and after["focused"] and after["visible"], "第四卡切换后焦点保留且不被粘性头部遮挡", result)
            context.close()

            context = browser.new_context(viewport={"width": width, "height": 800}, offline=True, device_scale_factor=1)
            page = context.new_page()
            listen(page)
            payload = json.dumps(fixtures["fourth_blocked"], ensure_ascii=True, separators=(",", ":"))
            page.add_init_script(script=injection(payload))
            page.goto(URL, wait_until="load")
            page.locator("#toggle-details").click()
            page.evaluate("window.scrollTo(0,Math.floor(document.documentElement.scrollHeight/2))")
            source_layout = page.evaluate("() => {const d=document.documentElement,e=document.querySelector('.synthetic-badge'),r=e.getBoundingClientRect(),hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);return {width:innerWidth,clientWidth:d.clientWidth,scrollWidth:d.scrollWidth,cards:document.querySelectorAll('#agent-progress .agent-card').length,text:e.innerText,visible:r.top>=0&&r.bottom<=innerHeight,hit:hit===e||e.contains(hit)};}")
            report["sourceLayouts"].append(source_layout)
            if width == 420:
                page.screenshot(path=str(ROOT / "evidence-fourth-blocked-420.png"))
            check(f"source-layout-{width}", source_layout["scrollWidth"] <= source_layout["clientWidth"] and source_layout["cards"] == 4 and source_layout["visible"] and source_layout["hit"] and source_layout["text"] == "测试夹具 · 模拟真实来源 · 未连接", "模拟真实来源四卡滚动后来源标识仍可见", source_layout)
            context.close()

        for name in ("long_snapshot_id", "long_response_id", "long_acceptance_id"):
            context = browser.new_context(viewport={"width": 210, "height": 800}, offline=True, device_scale_factor=1)
            page = context.new_page()
            listen(page)
            page.add_init_script(script=mutation_script(CASES[name], fixture))
            page.goto(URL, wait_until="load")
            page.locator("#toggle-details").click()
            dimensions = page.evaluate("() => ({clientWidth:document.documentElement.clientWidth,scrollWidth:document.documentElement.scrollWidth})")
            check(f"long-layout-{name}", dimensions["scrollWidth"] <= dimensions["clientWidth"], "120 字符公开标识在 210 CSS px 无横向溢出", dimensions)
            context.close()

        for name in ("projection_idempotent_invalid", "long_public_ids"):
            context = browser.new_context(viewport={"width": 210, "height": 800}, offline=True, device_scale_factor=1)
            page = context.new_page()
            listen(page)
            payload = json.dumps(projected[name], ensure_ascii=True, separators=(",", ":"))
            page.add_init_script(script=injection(payload))
            page.goto(URL, wait_until="load")
            page.locator("#toggle-details").click()
            dimensions = page.evaluate("() => ({clientWidth:document.documentElement.clientWidth,scrollWidth:document.documentElement.scrollWidth,projectionIssue:document.body.innerText.includes('投影结构待核')})")
            required_issue = name != "projection_idempotent_invalid" or dimensions["projectionIssue"]
            check(f"public-twice-layout-{name}", dimensions["scrollWidth"] <= dimensions["clientWidth"] and required_issue, "二次公开投影在 210 CSS px 保留问题且无横向溢出", dimensions)
            context.close()
        browser.close()

    external = sorted(set(x for x in report["requests"] if x.lower().startswith(("http:", "https:"))))
    check("offline requests", not external, "无 HTTP(S) 请求", external)
    check("console and page errors", not report["consoleErrors"] and not report["pageErrors"], "无控制台错误及页面异常", {"console": report["consoleErrors"], "page": report["pageErrors"]})
    report["status"] = "pass" if all(x["pass"] for x in report["checks"]) else "fail"
    report["passed"] = sum(x["pass"] for x in report["checks"])
    report["total"] = len(report["checks"])
    report["limitations"] = [
        "仅合成数据与 Headless Edge DOM；不是 DSH 字段确认或后端可信性证明",
        "未验证真实 Windows DPI、WebView2、原会话历史/记忆/规则/审批、刷新后焦点恢复或真实三端联动",
        "同源 HTTP 与公开响应检查见 same-origin-evidence.json",
    ]
    (ROOT / "self-check-evidence.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "passed": report["passed"], "total": report["total"], "failed": [x for x in report["checks"] if not x["pass"]], "external": external, "pageErrors": report["pageErrors"], "consoleErrors": report["consoleErrors"]}, ensure_ascii=True))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
