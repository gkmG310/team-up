"""Run an installed Team up production worker from its fixed SCM definition."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
import threading

PACKAGE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PACKAGE), str(PACKAGE / "src")]

from trisession.admin_auth import (get_current_windows_token_identity, is_allowed_protected_data_root,
                                 load_deployment_config, matches_service_worker_identity, verify_protected_path)
from trisession.windows_service import ServiceExit, run_service


def coordinator(root: Path, stop, ready) -> int:
    from scripts.six_host_shared_pilot import _strict_phase_json, run_bootstrap_coordinator, run_shared_coordinator

    config = root / "private"
    config_file = config / "deployment.json"
    try:
        deployment, _ = load_deployment_config(config_file)
        if not deployment or deployment.get("production_mode") is not True:
            return ServiceExit.INSTALL_CONFIGURATION_REJECTED
        raw = _strict_phase_json(config_file.read_bytes())
    except (OSError, ValueError):
        return ServiceExit.INSTALL_CONFIGURATION_REJECTED
    driver = run_shared_coordinator if deployment["shared_ledger_test"] else run_bootstrap_coordinator
    return driver(raw, config_dir=config, service_control=(stop, ready))


def signer(root: Path, stop, ready) -> int:
    from collections import deque
    from math import isfinite
    from time import time
    from scripts.codex_final_pilot import call, load_shared_signer_descriptor, read, shared_sign_once

    token = get_current_windows_token_identity()
    try:
        descriptor = load_shared_signer_descriptor(root, token.user_sid)
    except (OSError, ValueError):
        return ServiceExit.INSTALL_CONFIGURATION_REJECTED
    tag = root.name.rsplit("-", 1)[-1]
    if descriptor.get("deploymentId") != "DEP-SIX-PROD-" + tag:
        return ServiceExit.INSTALL_CONFIGURATION_REJECTED
    journal_dir = root / "signer-output"
    if not verify_protected_path(journal_dir, service_sid=token.user_sid, private=True, exact_trust=True):
        raise PermissionError("production signer journal directory is unverified")
    def unfinished_submissions():
        tasks = {}
        for path in journal_dir.glob("sign-journal-*.json"):
            if (not re.fullmatch(r"sign-journal-final-[a-f0-9]{24}\.json", path.name)
                    or not verify_protected_path(path, service_sid=token.user_sid, private=True, exact_trust=True)):
                raise PermissionError("production signer journal is unverified")
            entry = read(path)
            if entry.get("state") == "signed" and entry.get("submission") == "started":
                statement = entry["statement"]
                task_id, expires_at = statement["task_id"], statement["expires_at"]
                if type(expires_at) not in (int, float) or not isfinite(expires_at):
                    raise ValueError("invalid signer journal deadline")
                tasks[task_id] = max(tasks.get(task_id, 0), expires_at)
        return tasks

    recovery = unfinished_submissions()
    committed_tasks = deque(maxlen=64)
    ready()
    while not stop.is_set():
        for task_id, expires_at in sorted(recovery.items()):
            try:
                readback = call(descriptor, {"op": "accept_ready", "task_id": task_id})
                if not readback.get("ok"):
                    return 2
                if readback.get("committed"):
                    if shared_sign_once(descriptor, task_id, journal_dir).get("state") != "historical_committed":
                        return 2
                    committed_tasks.append(task_id)
                elif expires_at > time():
                    # The previous call may still be executing. Keep its journal
                    # and sign other tasks until the original statement expires.
                    continue
            except PermissionError:
                raise
            except OSError:
                recovery.update(unfinished_submissions())
                continue
            recovery.pop(task_id, None)
        try:
            state = call(descriptor, {"op": "accept_ready"})
        except PermissionError:
            raise
        except OSError:
            stop.wait(0.4)
            continue
        if state.get("ok") is not True:
            return 2
        tasks = state.get("taskIds") or ([state["taskId"]] if state.get("taskId") else [])
        if not isinstance(tasks, list):
            return 2
        for task in tasks:
            if stop.is_set():
                break
            if not isinstance(task, str) or not re.fullmatch(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", task):
                return 2
            if task in committed_tasks or task in recovery:
                continue
            try:
                outcome = shared_sign_once(descriptor, task, journal_dir)
            except PermissionError:
                raise
            except OSError:
                recovery.update(unfinished_submissions())
                continue
            if outcome.get("state") == "historical_committed":
                committed_tasks.append(task)
            elif outcome.get("state") in ("needs_verification", "sign_outcome_unknown"):
                recovery.update(unfinished_submissions())
            elif outcome.get("state") not in ("pending_human_approval", "approval_rejected", "approval_expired",
                                             "approval_task_inactive"):
                return 2
        stop.wait(0.4)
    return 0


def verifier(root: Path, stop, ready) -> int:
    from scripts.verifier_service import _load_verifier_descriptor, verifier_worker_lock
    from trisession import verifier_runner
    from trisession.admin_auth import call_admin_pipe
    from trisession.verifier_sandbox import probe_runtime
    import os
    import time

    desc_dir = root / "verifier-config"
    try:
        desc = _load_verifier_descriptor(desc_dir)
        if desc["verifierSid"] != get_current_windows_token_identity().user_sid:
            return ServiceExit.WORKER_IDENTITY_REJECTED
    except (OSError, ValueError, KeyError):
        return ServiceExit.WORKER_PATH_REJECTED
    pipe_name = str(desc["pipeName"])
    coord_sid = str(desc["coordinatorSid"])
    worker_id = f"TeamUpVerifier-{desc.get('deploymentId', '')}"
    def rpc(payload, *, timeout_sec: float = 10.0):
        return call_admin_pipe(
            pipe_name, payload, timeout_sec=timeout_sec, expected_server_sid=coord_sid,
            expected_server_mode="token_user", require_server_identity=True,
        )

    try:
        with verifier_worker_lock(desc_dir, str(desc["verifierSid"])):
            try:
                probe_runtime(
                    Path(sys.executable).resolve(strict=True),
                    Path(os.environ["SystemRoot"]),
                    node_deployment=(root, str(desc["verifierSid"])),
                )
            except (OSError, ValueError, KeyError):
                return ServiceExit.VERIFIER_RUNTIME_UNAVAILABLE
            deadline = time.monotonic() + 15.0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return ServiceExit.VERIFIER_COORDINATOR_UNAVAILABLE
                try:
                    status = rpc({"op": "verify_status"}, timeout_sec=min(2.0, max(0.2, remaining)))
                    break
                except PermissionError:
                    return ServiceExit.WORKER_IDENTITY_REJECTED
                except (ValueError, KeyError):
                    return ServiceExit.VERIFIER_COORDINATOR_UNAVAILABLE
                except OSError:
                    if stop.is_set():
                        return ServiceExit.VERIFIER_COORDINATOR_UNAVAILABLE
                    left = deadline - time.monotonic()
                    if left <= 0 or stop.wait(min(0.5, left)):
                        return ServiceExit.VERIFIER_COORDINATOR_UNAVAILABLE
            if not isinstance(status, dict):
                return ServiceExit.VERIFIER_COORDINATOR_UNAVAILABLE
            if status.get("ok") is not True:
                return ServiceExit.WORKER_IDENTITY_REJECTED
            ready()
            from concurrent.futures import ThreadPoolExecutor

            def _verifier_slot_loop(slot_idx: int) -> None:
                slot_worker = worker_id if slot_idx == 0 else f"{worker_id}-s{slot_idx}"
                while not stop.is_set():
                    try:
                        result = verifier_runner.run_once(
                            rpc, worker_id=slot_worker, cancelled=stop.is_set,
                            node_deployment=(root, str(desc["verifierSid"])),
                        )
                        if result is None:
                            stop.wait(0.2)
                    except (OSError, ValueError):
                        stop.wait(0.5)

            if isinstance(stop, threading.Event):
                with ThreadPoolExecutor(max_workers=3, thread_name_prefix="verifier-slot") as pool:
                    futures = [pool.submit(_verifier_slot_loop, idx) for idx in range(3)]
                    for fut in futures:
                        fut.result()
            else:
                _verifier_slot_loop(0)
    except (OSError, ValueError, KeyError):
        return ServiceExit.WORKER_PATH_REJECTED
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("worker", choices=("coordinator", "signer", "verifier"))
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    root = args.root
    package_map = {
        "coordinator": ("package", "TeamUpCoordinator", coordinator),
        "signer": ("signer-package", "TeamUpSigner", signer),
        "verifier": ("verifier-package", "TeamUpVerifier", verifier),
    }
    package_name, svc_name, driver = package_map[args.worker]

    def worker(stop, ready):
        token = get_current_windows_token_identity()
        if not matches_service_worker_identity(token, token.user_sid, production=True):
            return ServiceExit.WORKER_IDENTITY_REJECTED
        try:
            if (not root.is_absolute() or not is_allowed_protected_data_root(root.parent)
                    or not re.fullmatch(r"TeamUpR9SixProd-[a-f0-9]{8}", root.name)
                    or PACKAGE != (root / package_name).resolve()
                    or not verify_protected_path(Path(__file__).resolve(), service_sid=token.user_sid,
                                                 private=True, exact_trust=True)):
                return ServiceExit.WORKER_PATH_REJECTED
        except (OSError, RuntimeError):
            return ServiceExit.WORKER_PATH_REJECTED
        return driver(root, stop, ready)

    return run_service(svc_name, worker)


if __name__ == "__main__":
    raise SystemExit(main())
