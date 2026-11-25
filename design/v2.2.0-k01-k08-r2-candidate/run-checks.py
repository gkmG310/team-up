from pathlib import Path
from datetime import datetime, timezone
import json
import os
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
RUNS = [
    {
        "name": "offline",
        "script": "self-check.py",
        "log": "self-check.log",
        "exit": "self-check.exit",
        "evidence": "self-check-evidence.json",
        "screenshots": ["evidence-1120.png", "evidence-420.png", "evidence-four-cards.png", "evidence-fourth-blocked-420.png"],
    },
    {
        "name": "same-origin",
        "script": "same-origin-check.py",
        "log": "same-origin.log",
        "exit": "same-origin.exit",
        "evidence": "same-origin-evidence.json",
        "screenshots": ["same-origin-420.png"],
    },
    {
        "name": "r2-regression",
        "script": "r2-independent-check.py",
        "log": "r2-regression.log",
        "exit": "r2-regression.exit",
        "evidence": "r2-evidence/independent-results.json",
        "screenshots": ["r2-evidence/stale_sender_after_rebind.png", "r2-evidence/mismatched_actual_receipt_binding.png", "r2-evidence/extension_as_message_recipient.png", "r2-evidence/duplicate_ordinary_merge_action.png", "r2-evidence/malformed_extension_entire.png", "r2-evidence/historical_failed_bad_id.png"],
    },
]


def main():
    report = {
        "contractVersion": "2.2.0",
        "contractStatus": "candidate-awaiting-dsh-confirmation",
        "dshConfirmation": "pending",
        "integrationApproved": False,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "workingDirectory": str(ROOT),
        "python": sys.executable,
        "runs": [],
    }
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    for item in RUNS:
        command = [sys.executable, str(ROOT / item["script"])]
        with (ROOT / item["log"]).open("w", encoding="utf-8") as log:
            completed = subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, check=False)
        (ROOT / item["exit"]).write_text(str(completed.returncode) + "\n", encoding="utf-8")
        evidence_path = ROOT / item["evidence"]
        evidence = json.loads(evidence_path.read_text(encoding="utf-8")) if evidence_path.exists() else {}
        record = {
            "name": item["name"],
            "command": command,
            "exitCode": completed.returncode,
            "log": item["log"],
            "exitFile": item["exit"],
            "evidence": item["evidence"],
            "domOrScreenshotEvidence": item["screenshots"] + evidence.get("repairDomEvidence", []),
            "status": evidence.get("status"),
            "passed": evidence.get("passed"),
            "total": evidence.get("total"),
            "node": evidence.get("runtime", {}).get("node"),
        }
        report["runs"].append(record)
        print(json.dumps(record, ensure_ascii=True))
    report["status"] = "pass" if all(item["exitCode"] == 0 and item["status"] == "pass" for item in report["runs"]) else "fail"
    report["limitations"] = [
        "仅合成数据、Headless Edge 和进程内回环服务；不是 DSH 实际确认或真实后端验收",
        "真实 Windows DPI、WebView2、刷新后焦点恢复、原会话能力和真实三端联动未验证",
    ]
    (ROOT / "verification-runs.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "runs": len(report["runs"])}, ensure_ascii=True))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
