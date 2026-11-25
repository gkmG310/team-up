from __future__ import annotations
from copy import deepcopy
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import urllib.parse
from playwright.sync_api import sync_playwright

CANDIDATE = Path(__file__).resolve().parent
ROOT = CANDIDATE / "r2-evidence"
ROOT.mkdir(exist_ok=True)
EDGE = os.environ.get("SANYUAN_EDGE", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
NODE = os.environ.get("SANYUAN_NODE") or shutil.which("node")
assert NODE
fixtures = json.loads((CANDIDATE / "projection-fixtures.json").read_text(encoding="utf-8"))["fixtures"]
fixture = fixtures["projected_verified"]
samples = {"baseline": deepcopy(fixture)}

def add(name, value=fixture):
    samples[name] = deepcopy(value)
    return samples[name]

def kimi(data):
    return next(record for record in data["agents"] if record["id"] == "kimi")

def dsh(data):
    return next(record for record in data["agents"] if record["id"] == "dsh")

def codex(data):
    return next(record for record in data["agents"] if record["id"] == "codex")

data = add("stale_sender_after_rebind")
dsh(data)["hostRef"] = "SYNTHETIC-REBOUND-HOST"
dsh(data)["sessionRef"] = "SYNTHETIC-REBOUND-SESSION"
dsh(data)["assignment"]["currentAttemptId"] = "SYNTHETIC-NEXT-ATTEMPT"

data = add("future_linked_receipts")
for side, field in ((dsh(data), "receiverReceiptLink"), (codex(data), "codexSummaryReceiptLink")):
    rid = data["messages"][0][field]["receiptId"]
    next(receipt for receipt in side["receipts"] if receipt["id"] == rid)["time"] = "2030-01-01T00:00:00Z"

data = add("duplicated_transport")
msg = data["messages"][0]
did = msg["dispatchReceipt"]["id"]
msg["deliveryReceipt"]["id"] = did
msg["binding"]["messageDeliveryReceiptId"] = did
for agent in data["agents"]:
    for receipt in agent["receipts"]:
        if receipt.get("messageBinding", {}).get("messageId") == msg["id"]:
            receipt["messageBinding"]["messageDeliveryReceiptId"] = did

data = add("forged_projection_issue")
data["projectionIssues"] = ["messages[8742].state", "agents[7319].receipts[4512].state", "OWNED-FIXTURE-CANARY"]

data = add("idempotence_harness_optional")
del dsh(data)["harness"]

data = add("projection_canaries")
data["task"]["round"] = "a" * 64
data["task"]["title"] = "OWNED-FIXTURE-CANARY"
data["messages"][0]["acknowledgedAt"] = "Z:/OWNED-REVIEW-FIXTURE/nontime"
data["messages"][0]["state"] = "b" * 64
data["agents"][0]["activity"]["state"] = "completed"
data["projectionIssues"] = ["OWNED-FIXTURE-CANARY", "c" * 64, "Z:/OWNED-REVIEW-FIXTURE/nontime"]

data = add("foreign_timeout_session")
exc = next(item for item in data["exceptions"] if item.get("stop", {}).get("state") == "confirmed")
for part in [exc["stop"]["scope"], exc["stop"]["host"], *exc["stop"]["subtasks"], exc["stop"]["pendingWritesEvidence"]]:
    part["sessionRef"] = "OWNED-FOREIGN-SIMULATED-SESSION"

data = add("foreign_cancel_readback", fixtures["cancel_confirmed"])
cancel = next(item for item in data["userActions"] if item.get("type") == "cancel")
cancel["cancelEvidence"]["stop"]["pendingWritesEvidence"]["sessionRef"] = "OWNED-FOREIGN-SIMULATED-SESSION"

data = add("duplicate_native_sender")
agent = deepcopy(dsh(data))
agent["id"] = "OWNED-DUPLICATE-SENDER"
data["agents"].append(agent)

data = add("unknown_recipient")
data["messages"][0]["to"] = "OWNED-UNKNOWN-TARGET"

data = add("invalid_extension_child", fixtures["fourth_accepted_cannot_merge"])
data["extensionScenario"] = {"id": "OWNED-EXTENSION-SCENARIO", "agents": ["OWNED-INVALID-MEMBER"], "participantRefs": ["codex", "kimi"]}
data["extensionScenario"]["participantRefs"].append("OWNED-UNKNOWN-REF")

data = add("malformed_extension_entire", fixtures["fourth_accepted_cannot_merge"])
data["extensionScenario"] = [None]

add("extension_acceptance_not_applicable", fixtures["fourth_accepted_cannot_merge"])
add("extension_blocked_visible", fixtures["fourth_blocked"])
add("cancel_control", fixtures["cancel_confirmed"])

data = add("duplicate_cancel_action", fixtures["cancel_confirmed"])
cancel = deepcopy(next(item for item in data["userActions"] if item.get("type") == "cancel"))
data["userActions"].append(cancel)

data = add("duplicate_cancel_request", fixtures["cancel_confirmed"])
cancel = deepcopy(next(item for item in data["userActions"] if item.get("type") == "cancel"))
cancel["id"] = "OWNED-DISTINCT-CANCEL-ACTION"
data["userActions"].append(cancel)

add("historical_failed", fixtures["historical_failed_return_does_not_poison_current"])
data = add("historical_failed_bad_id", fixtures["historical_failed_return_does_not_poison_current"])
old = next(item for item in kimi(data)["receipts"] if item.get("state") == "failed")
old["id"] = ["OWNED-INVALID-HISTORICAL-RECEIPT-ID"]

data = add("mismatched_actual_receipt_binding")
for side, field in ((dsh(data), "receiverReceiptLink"), (codex(data), "codexSummaryReceiptLink")):
    link = data["messages"][0][field]
    receipt = next(item for item in side["receipts"] if item["id"] == link["receiptId"])
    receipt["messageBinding"] = deepcopy(link["messageBinding"])
    receipt["messageBinding"]["messageId"] = "OWNED-UNRELATED-MESSAGE"

data = add("duplicate_layout_recipient")
agent = deepcopy(kimi(data))
agent["hostRef"] = "OWNED-DISTINCT-HOST"
agent["sessionRef"] = "OWNED-DISTINCT-SESSION"
data["agents"].append(agent)

data = add("extension_as_message_recipient")
kimi(data)["syntheticExtension"] = True

data = add("duplicate_ordinary_merge_action")
data["userActions"].append(deepcopy(data["userActions"][0]))

data = add("sender_replaced_with_valid_participant")
data["messages"][0]["from"] = "codex"

data = add("sender_assignment_rebound")
dsh(data)["assignment"]["id"] = "SYNTHETIC-NEW-ASSIGNMENT"

data = add("recipient_host_rebound")
kimi(data)["hostRef"] = "SYNTHETIC-NEW-RECIPIENT-HOST"

for name, field, owner in (("receiver_actual_wrong_binding", "receiverReceiptLink", dsh), ("summary_actual_wrong_binding", "codexSummaryReceiptLink", codex)):
    data = add(name)
    link = data["messages"][0][field]
    receipt = next(item for item in owner(data)["receipts"] if item["id"] == link["receiptId"])
    receipt["messageBinding"]["messageId"] = "SYNTHETIC-UNRELATED-MESSAGE"

def replace_value(value, old, new):
    if isinstance(value, dict):
        return {key: replace_value(item, old, new) for key, item in value.items()}
    if isinstance(value, list):
        return [replace_value(item, old, new) for item in value]
    return new if value == old else value

for name, collision in (("transport_collides_receipt", lambda item: codex(item)["receipts"][1]["id"]), ("transport_collides_stop", lambda item: next(x for x in item["exceptions"] if x.get("stop", {}).get("state") == "confirmed")["stop"]["host"]["eventId"])):
    data = add(name)
    old = data["messages"][0]["dispatchReceipt"]["id"]
    samples[name] = replace_value(data, old, collision(data))

data = add("forged_nested_projection_issue")
data["projectionIssues"] = ["messages[8742].state", "agents[7319].receipts[4512].state", "messages[0].state"]

data = add("invalid_extension_with_valid_regions", fixtures["fourth_accepted_cannot_merge"])
data["extensionScenario"] = [None]

data = add("receiver_wrong_response_id")
link = data["messages"][0]["receiverReceiptLink"]
next(item for item in dsh(data)["receipts"] if item["id"] == link["receiptId"])["responseReceiptId"] = "SYNTHETIC-OLD-RESPONSE"

data = add("summary_wrong_acceptance_id")
link = data["messages"][0]["codexSummaryReceiptLink"]
next(item for item in codex(data)["receipts"] if item["id"] == link["receiptId"])["acceptanceId"] = "SYNTHETIC-OLD-ACCEPTANCE"

data = add("receiver_failed_receipt")
link = data["messages"][0]["receiverReceiptLink"]
next(item for item in dsh(data)["receipts"] if item["id"] == link["receiptId"])["state"] = "failed"

data = add("summary_invalid_kind")
link = data["messages"][0]["codexSummaryReceiptLink"]
next(item for item in codex(data)["receipts"] if item["id"] == link["receiptId"])["kind"] = "invalid"

data = add("extension_harness_recipient")
kimi(data).pop("syntheticExtension", None)
kimi(data)["harness"] = "synthetic-extension"

data = add("extension_harness_sender")
dsh(data).pop("syntheticExtension", None)
dsh(data)["harness"] = "synthetic-extension"

data = add("duplicate_acceptance_hidden_hash_conflict")
record = kimi(data)["acceptances"][0]
record.update({"sourceRef": "SYNTHETIC-REVIEW", "sourceVerified": True, "contentRef": "SYNTHETIC-CONTENT", "contentVerified": True})
conflicting = deepcopy(record)
conflicting["artifactHashes"]["focus-order"] = "f" * 64
kimi(data)["acceptances"].append(conflicting)

data = add("duplicate_acceptance_identical_verified")
record = kimi(data)["acceptances"][0]
record.update({"sourceRef": "SYNTHETIC-REVIEW", "sourceVerified": True, "contentRef": "SYNTHETIC-CONTENT", "contentVerified": True})
kimi(data)["acceptances"].append(deepcopy(record))

data = add("blocked_merge_action")
data["userActions"][0]["status"] = "blocked"

for name, issue in (("truncated_receipts", "agents[2].receipts"), ("truncated_messages", "messages"), ("truncated_actions", "userActions")):
    data = add(name)
    data["projectionIssues"] = [issue]

assert all(data.get("source", {}).get("testFixture") is True for data in samples.values())
fixture_path = ROOT / "independent-fixtures.json"
fixture_path.write_text(json.dumps(samples, ensure_ascii=False, indent=2), encoding="utf-8")
node_runner = """
const fs = require('fs');
const p = require(process.argv[1]);
const data = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const output = {};
for (const [name, value] of Object.entries(data)) {
  const one = p.projectPublicSnapshot(value);
  output[name] = {one, two: p.projectPublicSnapshot(JSON.parse(JSON.stringify(one)))};
}
process.stdout.write(JSON.stringify(output));
"""
proc = subprocess.run([NODE, "-e", node_runner, str(CANDIDATE / "public-projection.js"), str(fixture_path)], capture_output=True, encoding="utf-8", check=True)
outputs = json.loads(proc.stdout)
large_list_script = r"""
const fs = require('fs'), p = require(process.argv[1]);
const base = JSON.parse(fs.readFileSync(process.argv[2], 'utf8')).baseline;
const checks = {};
for (const [key, path] of [['receipts', 'agents[2].receipts'], ['messages', 'messages'], ['userActions', 'userActions']]) {
  const data = JSON.parse(JSON.stringify(base));
  const list = key === 'receipts' ? data.agents[2].receipts : data[key];
  while (list.length < 10001) list.push(null);
  const result = p.projectPublicSnapshot(data);
  const projected = key === 'receipts' ? result.agents[2].receipts : result[key];
  checks[key] = projected.length === 10000 && result.projectionIssues.includes(path);
}
process.stdout.write(JSON.stringify(checks));
"""
large_list = json.loads(subprocess.run([NODE, "-e", large_list_script, str(CANDIDATE / "public-projection.js"), str(fixture_path)], capture_output=True, encoding="utf-8", check=True).stdout)
(ROOT / "independent-projections.json").write_text(json.dumps(outputs, ensure_ascii=False, indent=2), encoding="utf-8")
assets = {"/": (CANDIDATE / "index.html").read_bytes()}
for name in ["app.js", "public-projection.js", "styles.css"]:
    assets["/" + name] = (CANDIDATE / name).read_bytes()

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/snapshot.js":
            key = urllib.parse.parse_qs(url.query).get("review", ["baseline"])[0]
            body = ("window.SANYUAN_SAMPLE=" + json.dumps(outputs[key]["one"], ensure_ascii=False) + ";\n").encode("utf-8")
        elif url.path == "/":
            key = urllib.parse.parse_qs(url.query).get("review", ["baseline"])[0]
            body = assets[url.path].replace(b'src="snapshot.js"', ('src="snapshot.js?review=' + key + '"').encode())
        else:
            body = assets.get(url.path)
        if body is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/css; charset=utf-8" if url.path.endswith(".css") else "application/javascript; charset=utf-8" if url.path.endswith(".js") else "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_):
        pass

server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
server_thread = threading.Thread(target=server.serve_forever, daemon=True)
server_thread.start()
origin = f"http://127.0.0.1:{server.server_port}"
results = {}
try:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=EDGE, headless=True, args=["--disable-background-networking", "--no-first-run"])
        context = browser.new_context(viewport={"width": 420, "height": 840})
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        for key in samples:
            page_errors.clear()
            page.goto(origin + "/?review=" + key, wait_until="load")
            result = page.evaluate("""() => {
              const read = s => [...document.querySelectorAll(s)].map(x => x.textContent.trim());
              return {
                fatal: read(".fatal-message"),
                stepText: read(".handoff-step"),
                mainCards: [...document.querySelectorAll('#agent-progress .agent-card')].map(x=>({id:x.dataset.agent, class:x.className, text:x.textContent})),
                actionText: read("#user-actions .action-card"),
                exceptionText: read("#exceptions .exception-card"),
                extensionText: read("#extension-scenario"),
                extensions: [...document.querySelectorAll('.agent-card.is-extension')].map(x=>({class:x.className, text:x.textContent, artifact:read('.agent-card.is-extension .artifact-state')})),
                messageText: read("#handoffs .message-card")
              };
            }""")
            result["pageErrors"] = list(page_errors)
            results[key] = result
            (ROOT / f"{key}.html").write_text(page.content(), encoding="utf-8")
            if key in ("stale_sender_after_rebind", "mismatched_actual_receipt_binding", "extension_as_message_recipient", "duplicate_ordinary_merge_action", "malformed_extension_entire", "historical_failed_bad_id"):
                page.screenshot(path=str(ROOT / f"{key}.png"), full_page=True)
        page.goto(origin + "/?review=baseline", wait_until="load")
        layout = {}
        for width in (1120, 560, 420, 320, 210):
            page.set_viewport_size({"width": width, "height": 840})
            layout[str(width)] = page.evaluate("""() => ({scroll:document.documentElement.scrollWidth, client:document.documentElement.clientWidth})""")
        page.set_viewport_size({"width": 420, "height": 840})
        page.reload(wait_until="load")
        page.keyboard.press("Tab")
        keyboard = page.evaluate("""() => ({tag: document.activeElement.tagName, label: document.activeElement.textContent.trim()})""")
        page.keyboard.press("Enter")
        jump = page.evaluate("document.activeElement.id")
        detail = page.locator("#agent-progress details summary").first
        detail.focus()
        detail.press("Space")
        keyboard["spaceOpensDetails"] = detail.evaluate("(el) => el.parentElement.open")
        keyboard["focusRetained"] = detail.evaluate("(el) => document.activeElement === el")
        detail.press("Enter")
        keyboard["enterClosesDetails"] = detail.evaluate("(el) => !el.parentElement.open")
        inline_blocked = page.evaluate("""() => {
          const script = document.createElement('script');
          script.textContent = 'window.ownedInlineExecutionMarker = true';
          document.head.appendChild(script);
          script.remove();
          return window.ownedInlineExecutionMarker !== true;
        }""")
        keyboard["jumpFocus"] = jump

        csp = page.evaluate("""() => document.querySelector('meta[http-equiv="Content-Security-Policy"]').content""")
        blocked_fetch = page.evaluate("""async () => { try { await fetch("/styles.css"); return false; } catch { return true; } }""")
        browser.close()
finally:
    server.shutdown()
    server.server_close()

def phrase(key, section, marker):
    value = results[key][section]
    return any(marker in line for line in value)

def accepted(key):
    return any(card["id"] == "kimi" and "status-codex-accepted" in card["class"] for card in results[key]["mainCards"])

checks = {
    "baseline_accepted_and_linked": accepted("baseline") and phrase("baseline", "stepText", "已接收") and phrase("baseline", "stepText", "已收到证据") and phrase("baseline", "stepText", "汇总"),
    "K01_duplicate_transport_is_blocked": not phrase("duplicated_transport", "stepText", "已接收"),
    "K01_stale_sender_after_rebind_is_blocked": not phrase("stale_sender_after_rebind", "stepText", "已接收"),
    "K01_future_linked_receipts_not_displayed": not phrase("future_linked_receipts", "stepText", "已收到证据") and not phrase("future_linked_receipts", "stepText", "汇总"),
    "K02_drop_forged_projection_issue_locations": outputs["forged_projection_issue"]["one"]["projectionIssues"] == ["projectionIssues"],
    "K02_secondary_projection_of_missing_harness": outputs["idempotence_harness_optional"]["one"] == outputs["idempotence_harness_optional"]["two"],
    "K02_strip_marker_digest_path": not any(marker in json.dumps(outputs["projection_canaries"]["one"], ensure_ascii=False) for marker in ("OWNED-FIXTURE-CANARY", "a"*64, "b"*64, "c"*64, "Z:/OWNED-REVIEW-FIXTURE")),
    "K03_foreign_timeout_scope_does_not_mark_stopped": not phrase("foreign_timeout_session", "exceptionText", "宿主及子任务已确认停写") and phrase("foreign_timeout_session", "exceptionText", "停写证据待核"),
    "K03_foreign_cancel_readback_does_not_confirm": not phrase("foreign_cancel_readback", "actionText", "停写证据已核"),
    "K04_duplicate_sender_rejected": not phrase("duplicate_native_sender", "stepText", "已接收"),
    "K04_unknown_recipient_rejected": not phrase("unknown_recipient", "stepText", "已接收"),
    "K05_invalid_member_and_ref_warn_locally": phrase("invalid_extension_child", "extensionText", "扩展场景列表结构待核"),
    "K05_entire_malformed_extension_warns_locally": phrase("malformed_extension_entire", "extensionText", "待核"),
    "K06_extension_label_artifact_and_lock": bool(results["extension_acceptance_not_applicable"]["extensions"]) and all("验收不适用" in item["text"] and "status-codex-accepted" not in item["class"] and all("验收不适用" in name for name in item["artifact"]) for item in results["extension_acceptance_not_applicable"]["extensions"]) and not phrase("extension_acceptance_not_applicable", "actionText", "批准合并"),
    "R2_blocked_extension_shows_both_facts": any("status-blocked" in card["class"] and "阻塞" in card["text"] and "验收不适用" in card["text"] for card in results["extension_blocked_visible"]["extensions"]),
    "K07_cancel_positive_control": phrase("cancel_control", "actionText", "停写证据已核"),
    "K07_duplicate_action_degraded": phrase("duplicate_cancel_action", "actionText", "取消待办 ID 缺失或重复") and not phrase("duplicate_cancel_action", "actionText", "停写证据已核"),
    "K07_duplicate_request_degraded": phrase("duplicate_cancel_request", "actionText", "取消请求事件被多个待办复用") and not phrase("duplicate_cancel_request", "actionText", "停写证据已核"),
    "history_plain_isolated": accepted("historical_failed") and phrase("historical_failed", "exceptionText", "历史回执待核"),
    "history_bad_id_isolated": accepted("historical_failed_bad_id") and phrase("historical_failed_bad_id", "exceptionText", "历史回执待核"),
    "K08_width_keyboard_CSP": all(dim["scroll"] == dim["client"] for dim in layout.values()) and keyboard["tag"] == "A" and keyboard["jumpFocus"] == "main" and keyboard["spaceOpensDetails"] and keyboard["focusRetained"] and keyboard["enterClosesDetails"] and "connect-src 'none'" in csp and blocked_fetch and inline_blocked,
    "K01_actual_linked_receipt_binding_checked": not phrase("mismatched_actual_receipt_binding", "stepText", "已收到证据") and not phrase("mismatched_actual_receipt_binding", "stepText", "汇总"),
    "K04_duplicate_layout_recipient_rejected": not phrase("duplicate_layout_recipient", "stepText", "已接收"),
    "K06_extension_message_recipient_stays_nonaccepted": not phrase("extension_as_message_recipient", "stepText", "Codex 已验收"),
    "K07_duplicate_ordinary_merge_stays_locked": not phrase("duplicate_ordinary_merge_action", "actionText", "批准合并"),
    "R2_sender_replaced_by_legal_participant": not phrase("sender_replaced_with_valid_participant", "stepText", "已接收") and not phrase("sender_replaced_with_valid_participant", "stepText", "汇总"),
    "R2_sender_assignment_rebound": not phrase("sender_assignment_rebound", "stepText", "已接收"),
    "R2_recipient_host_rebound": not phrase("recipient_host_rebound", "stepText", "已接收"),
    "R2_receiver_actual_binding_mismatch_blocks_chain": not phrase("receiver_actual_wrong_binding", "stepText", "已收到证据") and not phrase("receiver_actual_wrong_binding", "stepText", "汇总"),
    "R2_summary_actual_binding_mismatch": phrase("summary_actual_wrong_binding", "stepText", "已收到证据") and not phrase("summary_actual_wrong_binding", "stepText", "汇总"),
    "R2_transport_conflicts_with_receipt": not phrase("transport_collides_receipt", "stepText", "已接收"),
    "R2_transport_conflicts_with_stop_event": not phrase("transport_collides_stop", "stepText", "已接收"),
    "R2_forged_nested_coords_fail_closed": outputs["forged_nested_projection_issue"]["one"]["projectionIssues"] == ["projectionIssues", "messages[0].state"],
    "R2_complete_public_objects_idempotent": all(value["one"] == value["two"] for value in outputs.values()),
    "R2_malformed_extension_preserves_other_regions": phrase("invalid_extension_with_valid_regions", "extensionText", "待核") and len(results["invalid_extension_with_valid_regions"]["mainCards"]) > 0,
    "R2_extension_recipient_message_not_applicable": phrase("extension_as_message_recipient", "messageText", "验收不适用") and not phrase("extension_as_message_recipient", "stepText", "Codex 已验收") and not phrase("extension_as_message_recipient", "stepText", "汇总"),

    "R2_receiver_must_reference_current_response": not phrase("receiver_wrong_response_id", "stepText", "已收到证据") and not phrase("receiver_wrong_response_id", "stepText", "汇总"),
    "R2_summary_must_reference_current_acceptance": phrase("summary_wrong_acceptance_id", "stepText", "已收到证据") and not phrase("summary_wrong_acceptance_id", "stepText", "汇总"),
    "R2_failed_receiver_not_displayed": not phrase("receiver_failed_receipt", "stepText", "已收到证据") and not phrase("receiver_failed_receipt", "stepText", "汇总"),
    "R2_invalid_summary_kind_not_displayed": not phrase("summary_invalid_kind", "stepText", "汇总"),
    "R2_rebound_recipient_cannot_accept_or_merge": not accepted("recipient_host_rebound") and not phrase("recipient_host_rebound", "actionText", "批准合并"),
    "R2_extension_harness_recipient_not_accepted": phrase("extension_harness_recipient", "messageText", "验收不适用") and not phrase("extension_harness_recipient", "stepText", "Codex 已验收") and not phrase("extension_harness_recipient", "actionText", "批准合并"),
    "R2_extension_harness_sender_not_delivered": not phrase("extension_harness_sender", "stepText", "已接收") and not phrase("extension_harness_sender", "stepText", "汇总"),
    "R2_duplicate_acceptance_hidden_conflict_blocked": not accepted("duplicate_acceptance_hidden_hash_conflict") and not phrase("duplicate_acceptance_hidden_hash_conflict", "actionText", "批准合并"),
    "R2_identical_verified_acceptance_duplicate": accepted("duplicate_acceptance_identical_verified"),
    "R2_blocked_action_no_merge_guidance": not phrase("blocked_merge_action", "actionText", "批准合并"),
    "R2_actual_10001_item_lists_record_truncation": all(large_list.values()),
    "R2_truncated_receipts_no_acceptance": not accepted("truncated_receipts") and not phrase("truncated_receipts", "actionText", "批准合并"),
    "R2_truncated_messages_no_delivery": not phrase("truncated_messages", "stepText", "已接收"),
    "R2_truncated_actions_no_approval": not phrase("truncated_actions", "actionText", "批准合并"),
    "all_pages_rendered": all(not result["fatal"] and not result["pageErrors"] for result in results.values())
}
artifact = {"status": "pass" if all(checks.values()) else "fail", "passed": sum(checks.values()), "total": len(checks), "observedAt": datetime.now().astimezone().isoformat(), "transport": "temporary loopback HTTP only", "browser": EDGE, "runtime": {"node": NODE}, "checks": checks, "fixtures": results, "repairDomEvidence": [f"r2-evidence/{name}.html" for name in samples], "layouts": layout, "firstTab": keyboard, "csp": csp, "fetchBlocked": blocked_fetch, "inlineBlocked": inline_blocked}
(ROOT / "independent-results.json").write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
for key, passed in checks.items():
    print(f"{'PASS' if passed else 'FAIL'} {key}")
print(f"{sum(checks.values())}/{len(checks)} passed")
raise SystemExit(0 if all(checks.values()) else 1)