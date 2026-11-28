"""Run the Windows seven-harness synthetic bundle from an empty work directory."""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from verify_release import candidate_content_digest, check_artifacts, sha

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = "BUNDLE-MANIFEST.json"
SEAL = "EVIDENCE.sha256"
COMMANDS = "commands.json"
DEFAULT_DSH = r"D:\Program Files (x86)\DSH\DeepSeek Harness.exe"
RUNTIME_ENV = {
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "PROGRAMW6432", "SYSTEMDRIVE", "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_ARCHITEW6432", "NUMBER_OF_PROCESSORS", "OS", "PUBLIC", "USERNAME",
    "USERDOMAIN", "COMPUTERNAME",
}
BACKGROUND_FAILURES = ("Exception ignored in", "Traceback (most recent call last)",
                       "UnhandledPromiseRejection", "fatal error")


def read(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def fingerprint() -> str:
    digest, problems = candidate_content_digest(ROOT)
    if problems:
        raise ValueError("; ".join(problems))
    return digest


def check_bundle() -> None:
    files = read(ROOT / BUNDLE)
    actual_files = {path.relative_to(ROOT).as_posix() for path in ROOT.rglob("*")
                    if path.is_file() and path.name != BUNDLE}
    if not files or set(files) != actual_files:
        raise ValueError("bundle file set does not match the frozen manifest")
    for rel, expected in files.items():
        if not (ROOT / rel).resolve().is_relative_to(ROOT) or sha(ROOT / rel) != expected:
            raise ValueError(f"bundle byte mismatch: {rel}")


def command_list(work: Path, python: str, electron: str) -> dict[str, list[str]]:
    return {
        "preflight": [python, "-B", "scripts/verify_release.py", "--preflight", "--require-design"],
        "setup-ledger": [python, "-B", "tests/setup_case.py", str(work / "ledger")],
        "four": [python, "-B", "tests/run_acceptance.py", str(work / "ledger")],
        "six": [python, "-B", "tests/run_six_acceptance.py", str(work / "ledger")],
        "seven": [python, "-B", "tests/run_seven_acceptance.py", str(work / "seven")],
        "mvp": [python, "-B", "tests/run_seven_acceptance.py", str(work / "mvp"), "--mvp"],
        "scenarios": [python, "-B", "tests/scenario_acceptance.py", str(work / "scenario-copy")],
        "window": [python, "-B", "tests/window_acceptance.py", str(work / "ledger")],
        "window-timing": [python, "-B", "tests/window_timing.py", str(work / "window-timing")],
        "unittest": [python, "-B", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
        "setup-dsh": [python, "-B", "tests/setup_case.py", str(work / "dsh")],
        "dsh": [electron, "tests/dsh_lifecycle.mjs", str(work / "dsh")],
        "dsh-windows": [electron, "tests/dsh_windows.mjs", str(work / "dsh")],
        "dsh-approval": [electron, "tests/dsh_approval.mjs", str(ROOT), str(work / "dsh-approval"), python],
        "dsh-shared": [electron, "tests/dsh_approval.mjs", str(ROOT), str(work / "dsh-shared"), python, "shared"],
        "opencode-shared": [electron, "tests/opencode_shared_registration.mjs"],
        "final": [python, "-B", "scripts/run_unified_acceptance.py", "--final", "--work", str(work)],
    }


def stop_process_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe"
        subprocess.run([str(taskkill), "/PID", str(proc.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    else:
        os.killpg(proc.pid, signal.SIGKILL)
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=15)


def execute(label: str, argv: list[str], work: Path, env: dict[str, str],
            run_id: str, content: str) -> dict:
    evidence = work / "evidence"
    out, err = (evidence / f"{label}.{stream}.log" for stream in ("stdout", "stderr"))
    timeout = 900 if label in ("unittest", "scenarios") else 150
    child_env = dict(env)
    if label in ("dsh", "dsh-windows", "dsh-approval", "dsh-shared", "opencode-shared"):
        child_env["ELECTRON_RUN_AS_NODE"] = "1"
    started = datetime.now(timezone.utc).isoformat()
    timed_out = False
    with out.open("wb") as stdout, err.open("wb") as stderr:
        with subprocess.Popen(argv, cwd=ROOT, env=child_env, stdout=stdout, stderr=stderr,
                              start_new_session=os.name != "nt",
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0) as proc:
            try:
                exit_code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                stop_process_tree(proc)
                exit_code = 124
    exit_path = evidence / f"{label}.exit.txt"
    exit_path.write_text(f"exit={exit_code}\n", encoding="utf-8")
    return {"stage": label, "argv": argv, "cwd": str(ROOT),
            "programSha": sha(Path(argv[0])), "runnerSha": sha(Path(__file__)),
            "runId": run_id, "contentBefore": content, "contentAfter": fingerprint(),
            "exit": exit_code, "timedOut": timed_out, "timeoutSeconds": timeout,
            "startedAt": started, "finishedAt": datetime.now(timezone.utc).isoformat(),
            "stdoutSha": sha(out), "stderrSha": sha(err), "exitSha": sha(exit_path)}


def check_steps(work: Path, require_final: bool) -> dict:
    evidence = work / "evidence"
    data = read(evidence / COMMANDS)
    root_hash = sha(ROOT / "docs/CANDIDATE.sha256")
    if data["candidateManifestSha256"] != root_hash or data["candidateContentSha256"] != fingerprint():
        raise ValueError("candidate identity differs from the executed candidate")
    expected = command_list(Path(data["work"]), data["python"], data["electron"])
    if not require_final:
        del expected["final"]
    if [rec["stage"] for rec in data["steps"]] != list(expected):
        raise ValueError("missing, extra, or out-of-order execution step")
    program_hashes = data["programs"]
    for item in data["steps"]:
        label = item["stage"]
        expected_argv = expected[label]
        if (item["argv"] != expected_argv or item["cwd"] != data["cwd"]
                or item["programSha"] != program_hashes[expected_argv[0]]
                or item["runnerSha"] != sha(Path(__file__))
                or item["runId"] != data["runId"]
                or item["contentBefore"] != data["candidateContentSha256"]
                or item["contentAfter"] != data["candidateContentSha256"]
                or item["exit"] != 0 or item["timedOut"] is not False):
            raise ValueError(f"execution identity, exit or timeout mismatch: {label}")
        for suffix, key in (("stdout.log", "stdoutSha"), ("stderr.log", "stderrSha"),
                            ("exit.txt", "exitSha")):
            path = evidence / f"{label}.{suffix}"
            if sha(path) != item[key]:
                raise ValueError(f"execution log mismatch: {path.name}")
            if suffix == "exit.txt" and path.read_text(encoding="utf-8").strip() != "exit=0":
                raise ValueError(f"execution exit mismatch: {path.name}")
            if suffix != "exit.txt":
                text = path.read_text(encoding="utf-8", errors="replace")
                if any(marker in text for marker in BACKGROUND_FAILURES):
                    raise ValueError(f"unhandled execution failure: {path.name}")
    return data


def summarize_results(work: Path, data: dict) -> dict:
    run_id = data["runId"]
    ledger = work / "ledger/evidence"
    dsh = work / "dsh/evidence"
    files = {
        "four": ledger / "acceptance-result.json", "six": ledger / "six-result.json",
        "seven": work / "seven/evidence/seven-result.json",
        "mvp": work / "mvp/evidence/mvp-result.json",
        "dsh": dsh / "dsh-lifecycle-result.json", "dshWindows": dsh / "dsh-windows-result.json",
        "dshApproval": work / "dsh-approval/result.json",
        "dshShared": work / "dsh-shared/result.json",
        "scenarios": work / "scenario-copy/scenarios-result.json",
        "window": ledger / "window-result.json",
        "windowTiming": work / "window-timing/evidence/window-timing.json",
    }
    results = {}
    for name, path in files.items():
        result = read(path)
        if result.get("ok") is not True or result.get("runId") != run_id:
            raise ValueError(f"unsuccessful or different-run result: {name}")
        if name == "seven" and (result["source"] != "synthetic" or result["hostCalls"] != 0
                                or len(result["roles"]) != 7 or result["concurrentClaims"] != 6
                                or result["readback"]["finalAccepts"] != 1):
            raise ValueError("seven-participant acceptance lacks required scope or evidence")
        if name == "mvp" and (result["source"] != "synthetic" or result["hostCalls"] != 0
                              or set(result["roles"]) != {"codex", "dsh", "kimiwork", "kimicode", "opencode", "antigravity"}
                              or len(result["roles"]) != 6 or result["concurrentClaims"] != 5
                              or result["readback"]["finalAccepts"] != 1 or result["readback"]["messages"] != 6):
            raise ValueError("six-host MVP acceptance lacks required scope or evidence")
        if name == "dshApproval" and (
            result.get("scope") != "isolated_official_pipeline_with_synthetic_host_and_approval"
            or result.get("shared") is not False
            or any(type(result.get(key)) is not int or result[key] != count for key, count in (
                ("wrongSessionCalls", 0), ("deniedPolicyCalls", 0), ("list", 1),
                ("claim", 1), ("submit", 1), ("submitRecovered", 1),
            ))
        ):
            raise ValueError("DSH approval acceptance lacks required scope or counts")
        if name == "dshShared" and (
            result.get("scope") != "isolated_official_pipeline_with_synthetic_host_and_approval"
            or result.get("shared") is not True
            or any(type(result.get(key)) is not int or result[key] != count for key, count in (
                ("wrongSessionCalls", 0), ("deniedPolicyCalls", 0), ("list", 1), ("claim", 1),
                ("submit", 1), ("submitRecovered", 1), ("message", 1),
                ("messageRecovered", 1), ("wrongSessionMessageCalls", 0),
            ))
        ):
            raise ValueError("DSH shared acceptance lacks required scope or counts")
        if name == "windowTiming" and (result["cards"] != 7 or result["narrow"]["cards"] != 7
                                       or len(result["updates"]) != 3
                                       or any(change["seconds"] > 5 for change in result["updates"])
                                       or result["disconnect"]["seconds"] > 5
                                       or result["recovery"]["seconds"] > 5):
            raise ValueError("seven-participant window acceptance lacks required counts or timing")
        results[name] = {"path": path.relative_to(work).as_posix(), "sha256": sha(path)}
    stderr = (work / "evidence/unittest.stderr.log").read_text(encoding="utf-8")
    count = re.search(r"Ran (\d+) tests", stderr)
    if not count or not re.search(r"\nOK\s*$", stderr) or int(count[1]) < 315:
        raise ValueError("unittest completion, count or skip check failed")
    return {"ok": True, "runId": run_id, "manifestSha256": data["candidateManifestSha256"],
            "results": results, "unitTests": int(count[1])}


def final_check(work: Path) -> None:
    summary = summarize_results(work, check_steps(work, require_final=False))
    write(work / "evidence/run-summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False))


def evidence_tree(work: Path) -> dict[str, str]:
    files = {}
    for path in work.rglob("*"):
        if not path.is_file() or path == work / SEAL:
            continue
        if not path.resolve().is_relative_to(work):
            raise ValueError("non-local evidence path")
        files[path.relative_to(work).as_posix()] = sha(path)
    return files


def verify_evidence(work: Path) -> None:
    check_bundle()
    data = check_steps(work, require_final=True)
    if evidence_tree(work) != read(work / SEAL):
        raise ValueError("sealed evidence differs, including the final gate log and exit")
    if summarize_results(work, data) != read(work / "evidence/run-summary.json"):
        raise ValueError("sealed summary differs from the rechecked results")


def run(work: Path, electron: str) -> None:
    if work.is_relative_to(ROOT) or ROOT.is_relative_to(work):
        raise ValueError("Work must be independent of the candidate")
    if work.exists() and (not work.is_dir() or any(work.iterdir())):
        raise ValueError("Work must be an empty directory")
    check_bundle()
    problems, artifacts = check_artifacts(ROOT, require_design=True)
    if problems:
        raise ValueError("; ".join(problems))
    pinned = read(ROOT / "docs/CONTROLLED-RUNNER.json")
    python = Path(sys.executable).resolve()
    electron = str(Path(electron).resolve(strict=True))
    if not any(item.get("sha256") == sha(python) and item.get("version") == sys.version
               for item in pinned["interpreters"]):
        raise ValueError("Python interpreter is not in the candidate allowlist")
    evidence = work / "evidence"
    evidence.mkdir(parents=True)
    profile, scratch = work / "profile", work / "scratch"
    for item in (profile / "roaming", profile / "local", scratch):
        item.mkdir(parents=True)
    env = {name: value for name, value in os.environ.items() if name.upper() in RUNTIME_ENV}
    run_id = "unified-" + uuid.uuid4().hex
    env.update(USERPROFILE=str(profile), APPDATA=str(profile / "roaming"),
               LOCALAPPDATA=str(profile / "local"), TEMP=str(scratch), TMP=str(scratch),
               PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", PYTHONUTF8="1",
               PYTHONPATH=str(ROOT / "src"), TRISESSION_RUN_ID=run_id)
    content = fingerprint()
    data = {"runId": run_id, "candidateManifestSha256": artifacts["candidateSha"],
            "candidateContentSha256": content, "cwd": str(ROOT), "work": str(work),
            "python": str(python), "electron": electron, "interpreterVersion": sys.version,
            "programs": {str(python): sha(python), electron: sha(Path(electron))},
            "environmentKeys": sorted(env), "steps": []}
    for label, argv in command_list(work, str(python), electron).items():
        step = execute(label, argv, work, env, run_id, content)
        data["steps"].append(step)
        write(evidence / COMMANDS, data)
        print(f"{label}: exit={step['exit']} timedOut={step['timedOut']}", flush=True)
        if step["exit"] != 0 or step["contentBefore"] != step["contentAfter"]:
            raise ValueError(f"stage failed: {label}; see {evidence}")
    write(work / SEAL, evidence_tree(work))
    verify_evidence(work)
    print("PASS unified-mcp synthetic acceptance")
    print(f"runId={run_id}")
    print(f"manifestSha256={artifacts['candidateSha']}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--electron", default=DEFAULT_DSH)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--final", action="store_true")
    mode.add_argument("--verify-evidence", action="store_true")
    args = parser.parse_args()
    try:
        work = args.work.resolve()
        if args.final:
            final_check(work)
        elif args.verify_evidence:
            verify_evidence(work)
            print("PASS sealed unified acceptance evidence")
        else:
            run(work, args.electron)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
