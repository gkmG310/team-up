"""Murphy's-law regression tests for V2.3.4 stability, observability, export hygiene & UI terminal states."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import headless_desktop
import teamup_cli
from trisession import headless_coordinator, project_export, readable_diff, task_stop_closeout
from trisession.attempt_worktree import _git


def test_antigravity_command_uses_stream_json_and_anti_fake_types():
    argv = headless_desktop.command(
        "antigravity", Path(r"C:\fake\agy.exe"), Path(r"C:\wt\a"),
        {"id": "a" * 32, "taskId": "T-1", "goal": "implement", "scope": "s", "paths": ["a.py"]},
    )
    idx = argv.index("--output-format")
    assert argv[idx + 1] == "stream-json"
    prompt = argv[argv.index("--print") + 1]
    assert "shims.d.ts" in prompt
    assert "dependency_missing" in prompt


def test_antigravity_session_id_and_actual_model_dual_format():
    stream_out = "\n".join([
        json.dumps({"event": "init", "conversation_id": "conv-stream-123"}),
        json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "write_file"}}),
        json.dumps({
            "event": "result",
            "result": {"conversation_id": "conv-stream-123", "status": "SUCCESS", "actualModel": "gemini-4-neon-high"},
        }),
    ])
    assert headless_desktop.session_id("antigravity", stream_out) == "conv-stream-123"
    assert headless_desktop._actual_model("antigravity", stream_out.encode("utf-8"), "conv-stream-123") == "gemini-4-neon-high"

    # Legacy single-object JSON stays supported.
    legacy_out = json.dumps({"conversation_id": "conv-legacy-456", "status": "SUCCESS", "model": "gemini-4-neon-high"})
    assert headless_desktop.session_id("antigravity", legacy_out) == "conv-legacy-456"
    assert headless_desktop._actual_model("antigravity", legacy_out.encode("utf-8"), "conv-legacy-456") == "gemini-4-neon-high"

    # Failed stream result must NOT return a session id.
    failed_out = json.dumps({"event": "result", "result": {"conversation_id": "conv-fail", "status": "ERROR"}})
    assert headless_desktop.session_id("antigravity", failed_out) is None


def test_live_progress_tracker_redacts_secrets_and_caps_lines():
    import time
    tracker = headless_desktop._LiveProgressTracker(started_at_ms=int(time.time() * 1000) - 42500)
    for i in range(15):
        line = json.dumps({
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"parameters": {"CommandLine": f"echo line_{i} API_KEY=sk-secretvalue1234567890"}},
            },
        })
        tracker.observe_output("stdout", (line + "\n").encode("utf-8"))
    tracker.observe_progress({"elapsedSec": 42.5, "cpuSeconds": 3.25, "fsChanges": 7, "outputBytes": 4096})
    snap = tracker.snapshot()
    assert 40.0 <= snap["elapsedSec"] <= 60.0
    assert snap["cpuSeconds"] == 3.25
    assert snap["fsChanges"] == 7
    assert len(snap["tailLines"]) == 10
    assert all("sk-secretvalue1234567890" not in line for line in snap["tailLines"])
    assert "sk-secretvalue1234567890" not in snap.get("lastTool", "")

    sanitized = headless_coordinator._sanitize_live_progress(snap)
    assert sanitized is not None
    assert sanitized["cpuSeconds"] == 3.25
    assert sanitized["fsChanges"] == 7
    # Unknown extra keys must be rejected by strict whitelist.
    assert headless_coordinator._sanitize_live_progress({**snap, "injected": "bad"}) is None


def test_codex_sandbox_unhealthy_evicts_from_observations(tmp_path):
    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_bytes(b"stub")
    observations: dict = {}
    fake_held = {
        "path": fake_codex,
        "sha256": "a" * 64,
        "trust_mode": "pinned_sha256",
        "dependencies": {},
        "pin": {"path": str(fake_codex), "sha256": "a" * 64, "version": "0.174.0-alpha.17"},
    }
    with patch.object(headless_desktop, "verified_cli") as mock_vcli, \
         patch.object(headless_desktop, "verified_cli_version", return_value="0.174.0-alpha.17"), \
         patch.object(headless_desktop, "_probe_codex_mxc_sandbox", return_value=False):
        mock_vcli.return_value.__enter__.return_value = fake_held
        report = headless_desktop.probe_configured_clis(
            {"cli": {"codex": fake_held["pin"]}},
            deployment_id="DEP-TEST",
            health_path=tmp_path / "cli-health.json",
            observations=observations,
            public_dir=tmp_path,
        )
    assert report["roles"]["codex"]["status"] == "unavailable"
    assert report["roles"]["codex"]["errorCode"] == "sandbox_unhealthy"
    assert "codex" not in observations


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


def test_incremental_bundle_strips_headless_receipt_without_mutating_staging(tmp_path):
    repo = tmp_path / "staging.git"
    work = tmp_path / "work"
    _run_git(tmp_path, "init", "--bare", str(repo))
    _run_git(tmp_path, "init", str(work))
    _run_git(work, "config", "user.email", "t@example.com")
    _run_git(work, "config", "user.name", "Test")
    (work / "README.md").write_text("base\n", encoding="utf-8")
    _run_git(work, "add", "README.md")
    _run_git(work, "commit", "-m", "base")
    base = _run_git(work, "rev-parse", "HEAD")

    # Add real code file + internal Team Up receipt file (as coordinator pin_worktree does).
    (work / "app.py").write_text("print('clean')\n", encoding="utf-8")
    receipt_name = "teamup-headless-0123456789abcdef0123.json"
    (work / receipt_name).write_text('{"origin":"headless_cli_job"}\n', encoding="utf-8")
    _run_git(work, "add", "app.py", receipt_name)
    _run_git(work, "commit", "-m", "Team up handback teamup/T-1/opencode/a1")
    pinned = _run_git(work, "rev-parse", "HEAD")

    ref = "refs/heads/teamup/T-1/opencode/a1"
    _run_git(work, "push", str(repo), f"{base}:refs/heads/base", f"{pinned}:{ref}")

    bundle_bytes, exported_heads = project_export._incremental_bundle(repo, base, {ref: pinned})
    assert ref in exported_heads
    clean_sha = exported_heads[ref]
    assert clean_sha != pinned

    # Staging repo ref MUST remain completely untouched with original pinned commit.
    staging_ref = _run_git(repo, "rev-parse", ref)
    assert staging_ref == pinned

    # Fetch exported bundle into a fresh clone at base and verify receipt is GONE while app.py is intact.
    consumer = tmp_path / "consumer"
    _run_git(tmp_path, "init", str(consumer))
    _run_git(consumer, "fetch", str(repo), f"{base}:refs/heads/main")
    _run_git(consumer, "checkout", "main")
    bundle_file = tmp_path / "delivery.bundle"
    bundle_file.write_bytes(bundle_bytes)
    _run_git(consumer, "bundle", "verify", str(bundle_file))
    _run_git(consumer, "fetch", str(bundle_file), f"{ref}:refs/heads/imported")
    files = _run_git(consumer, "ls-tree", "-r", "--name-only", "refs/heads/imported").splitlines()
    assert "app.py" in files
    assert "README.md" in files
    assert receipt_name not in files


def test_cli_wait_supports_request_alias_and_adminreq():
    p = teamup_cli.parser()
    args = p.parse_args(["wait", "--request", "adminreq-" + "a" * 32, "--until", "approved", "--timeout", "5"])
    wb = MagicMock()
    wb.call.return_value = {
        "ok": True,
        "items": [{"request_id": "adminreq-" + "a" * 32, "outcome": "approved", "kind": "policy"}],
    }
    res = teamup_cli.run(args, wb)
    assert res["ok"] is True
    assert res["event"] == "approved"
    assert res["requestId"] == "adminreq-" + "a" * 32


def test_cli_status_compact_and_task_tail():
    p = teamup_cli.parser()
    fake_lookup = {
        "ok": True,
        "task": {
            "taskRef": "TASK-11223344",
            "projectId": "proj-ed15ec8619f6",
            "title": "Test batch",
            "phase": "进行中",
            "startState": "committed",
            "collectReady": False,
            "poolTerminal": False,
            "dispatchPool": {
                "counts": {"total": 1, "running": 1, "green": 0, "red": 0},
                "roleHealth": {"codex": {"consecutiveFastFailures": 0, "tripped": False}},
                "cards": [{
                    "cardId": "card-a",
                    "status": "executing",
                    "assignedRole": "opencode",
                    "attempt": 1,
                    "maxAttempts": 3,
                    "startedAt": 1000,
                    "commitSha": None,
                    "reasonCode": None,
                    "reasonZh": None,
                    "liveProgress": {
                        "elapsedSec": 95.2,
                        "cpuSeconds": 4.1,
                        "outputBytes": 1024,
                        "fsChanges": 3,
                        "lastActivityAt": 96200,
                        "lastTool": "run_command: pytest",
                        "tailLines": ["running test_a.py", "1 passed"],
                    },
                }],
            },
        },
        "messages": [{"body": "X" * 10000}],
    }
    wb = MagicMock()
    wb.call.return_value = fake_lookup

    compact_args = p.parse_args(["task", "status", "--task", "TASK-11223344", "--compact"])
    compact_res = teamup_cli.run(compact_args, wb)
    assert compact_res["compact"] is True
    assert "messages" not in compact_res
    assert compact_res["cards"][0]["liveProgress"]["lastTool"] == "run_command: pytest"
    assert "tailLines" not in compact_res["cards"][0]["liveProgress"]

    tail_args = p.parse_args(["task", "tail", "--task", "TASK-11223344", "--card", "card-a"])
    tail_res = teamup_cli.run(tail_args, wb)
    assert tail_res["ok"] is True
    assert tail_res["cards"][0]["liveProgress"]["tailLines"] == ["running test_a.py", "1 passed"]


def test_readable_diff_timeout_hardened_and_frozen_ui_valid():
    assert readable_diff._GIT_SECONDS >= 8.0
    vendor = ROOT / "window" / "kimi_vendor"
    frozen = json.loads((vendor / "FROZEN.json").read_text(encoding="utf-8"))
    import hashlib
    for name in ("workbench.js", "styles.css"):
        raw = (vendor / name).read_bytes().replace(b"\r\n", b"\n")
        assert hashlib.sha256(raw).hexdigest().upper() == frozen["files"][name]
    js = (vendor / "workbench.js").read_text(encoding="utf-8")
    assert "is-cancelled" in js
    assert "已结束 · 未验收" in js
    assert "sandbox_unhealthy" in js
    assert "hasSnapshotView ? (snapshot?.task?.stage?.label" in js


def test_adversarial_fixes_redact_first_ops_label_and_antigravity_diag():
    from trisession import approval_history, ops_engine
    from trisession.headless_job import HeadlessProcessResult
    import sqlite3

    # P1 #4 (Rev 1): Secret straddling 160-char boundary must be redacted BEFORE truncation.
    prefix = "x" * 145 + " "
    secret_url = "https://user:SuperSecretPass999@example.com/api"
    raw = {
        "elapsedSec": 10.0,
        "lastTool": f"run_command: C:\\Users\\Administrator\\secret.py\ninjected",
        "tailLines": [prefix + secret_url],
    }
    clean = headless_coordinator._sanitize_live_progress(raw)
    assert clean is not None
    assert "SuperSecretPass999" not in clean["tailLines"][0]
    assert "\n" not in clean["lastTool"]
    assert "C:\\Users\\Administrator" not in clean["lastTool"]

    # P1 #4 (Rev 2): ops_engine preserves sandbox_unhealthy instead of downgrading to cli_probe_error.
    sanitized_health = ops_engine.sanitize_cli_health({
        "schema": "teamup.cli_health.v1",
        "roles": {
            "codex": {
                "configured": True, "pinVerified": False, "status": "unavailable",
                "errorCode": "sandbox_unhealthy", "version": "", "pinnedVersion": "0.174.0-alpha.17",
            }
        },
    })
    assert sanitized_health["roles"]["codex"]["errorCode"] == "sandbox_unhealthy"

    # P1 #6 + P2 #7 (Rev 2): Antigravity stream-json wrapped result error & terminal status check.
    err_stream = "\n".join([
        json.dumps({"event": "result", "result": {"conversation_id": "conv-1", "status": "SUCCESS"}}),
        json.dumps({"event": "result", "result": {"conversation_id": "conv-1", "status": "ERROR", "denied_actions": [{"action": "command"}]}}),
    ])
    assert headless_desktop.session_id("antigravity", err_stream) is None
    diag = headless_desktop._worker_diagnostic(HeadlessProcessResult("exited", 0, err_stream.encode("utf-8"), b""))
    assert diag == "tool_permission_denied"

    # P0 #2 (Rev 2): Narrow Medium-IL adminreq-<32hex> lookup in approval_history.
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE pending_admin_requests ("
        "request_id TEXT, kind TEXT, project_id TEXT, desktop_session INTEGER, "
        "state TEXT, created_at REAL, decided_at REAL, expires_at REAL)"
    )
    req_id = "adminreq-" + "b" * 32
    conn.execute(
        "INSERT INTO pending_admin_requests VALUES (?,?,?,?,?,?,?,?)",
        (req_id, "policy", "proj-default", 1, "approved", 100.0, 105.0, 700.0),
    )
    res_same = approval_history.query_history_with_conn(
        conn, high_detail=False, project_id="proj-default", desktop_session=1, task_ref=req_id,
    )
    assert len(res_same["items"]) == 1
    assert res_same["items"][0]["outcome"] == "approved"
    res_other = approval_history.query_history_with_conn(
        conn, high_detail=False, project_id="proj-default", desktop_session=2, task_ref=req_id,
    )
    assert res_other["items"] == []

