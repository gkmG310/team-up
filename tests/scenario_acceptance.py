"""Run the 15 inherited end-to-end scenarios in a throwaway copy of this candidate."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

CAND = Path(__file__).resolve().parents[1]
work = Path(sys.argv[1]).resolve()
if work.exists() and (not work.is_dir() or any(work.iterdir())):
    raise SystemExit("scenario acceptance requires an empty working directory")
work.mkdir(parents=True, exist_ok=True)
for name in ("src", "config", "fixtures", "scripts"):
    shutil.copytree(CAND / name, work / name)
shutil.copy2(CAND / "tri.cmd", work / "tri.cmd")
env = dict(os.environ)
env["PYTHONPATH"] = str(work / "src")
env["PYTHONIOENCODING"] = "utf-8"
proc = subprocess.run([sys.executable, str(work / "scripts" / "run_scenarios.py")],
                      cwd=str(work), env=env, capture_output=True, text=True,
                      encoding="utf-8", timeout=600)
(work / "scenarios.stdout.log").write_text(proc.stdout, encoding="utf-8")
(work / "scenarios.stderr.log").write_text(proc.stderr, encoding="utf-8")
summary_files = sorted((work / "runs").glob("*/summary.json"))
summary = json.loads(summary_files[-1].read_text(encoding="utf-8")) if summary_files else {}
payload = {
    "runId": os.environ.get("TRISESSION_RUN_ID", ""),
    "ok": proc.returncode == 0 and bool(summary.get("passed"))
          and len(summary.get("scenarios", [])) == 15,
    "exit": proc.returncode,
    "scenarioCount": len(summary.get("scenarios", [])),
    "passedCount": sum(1 for s in summary.get("scenarios", []) if s.get("passed")),
    "summary": summary,
}
out = work / "scenarios-result.json"
out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps({k: payload[k] for k in ("ok", "exit", "scenarioCount", "passedCount")},
                 ensure_ascii=False))
sys.exit(0 if payload["ok"] else 1)
