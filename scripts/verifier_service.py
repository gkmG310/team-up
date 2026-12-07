"""Isolated low-privilege TeamUpVerifier worker entrypoint for declarative native verify_hooks."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
from typing import Any

from trisession import verifier_runner
from trisession.admin_auth import call_admin_pipe, verify_protected_path


def _load_verifier_descriptor(config_dir: Path) -> dict[str, Any]:
    path = config_dir / "connection.json"
    if not path.is_file():
        raise FileNotFoundError(f"Missing verifier descriptor: {path}")
    data = json.loads(path.read_bytes())
    if (
        not isinstance(data, dict)
        or not data.get("pipeName")
        or not data.get("verifierSid")
        or not data.get("coordinatorSid")
    ):
        raise ValueError("Invalid verifier descriptor")
    if not verify_protected_path(path, service_sid=str(data["verifierSid"]), private=True, exact_trust=True):
        raise PermissionError("Verifier descriptor ACL is untrusted")
    return data


def verifier_worker_lock(config_dir: Path, verifier_sid: str):
    from trisession.lifecycle import _exclusive_lock_handle

    runtime = config_dir.parent / "verifier-runtime"
    if not verify_protected_path(runtime, service_sid=verifier_sid, private=True, exact_trust=True):
        raise PermissionError("Verifier runtime ACL is untrusted")
    return _exclusive_lock_handle(runtime / "worker.lock")


def serve_verifier(config_dir: Path, *, poll_interval: float = 0.5, once: bool = False) -> int:
    desc = _load_verifier_descriptor(config_dir)
    pipe_name = str(desc["pipeName"])
    coord_sid = str(desc["coordinatorSid"])
    worker_id = f"TeamUpVerifier-{desc.get('deploymentId', '')}"

    def rpc(payload: dict[str, Any]) -> dict[str, Any]:
        return call_admin_pipe(
            pipe_name,
            payload,
            timeout_sec=10.0,
            expected_server_sid=coord_sid,
            expected_server_mode="token_user",
            require_server_identity=True,
        )

    with verifier_worker_lock(config_dir, str(desc["verifierSid"])):
        while True:
            try:
                res = verifier_runner.run_once(
                    rpc, worker_id=worker_id,
                    node_deployment=(config_dir.parent, coord_sid, str(desc["verifierSid"])),
                )
            except Exception as exc:  # noqa: BLE001
                if once:
                    print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
                    return 1
                res = None
            if once:
                print(json.dumps({"ok": True, "processed": bool(res)}, ensure_ascii=False))
                return 0
            if res is None:
                time.sleep(max(0.1, float(poll_interval)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TeamUpVerifier low-privilege verify_hooks worker")
    parser.add_argument("--config-dir", required=True)
    parser.add_argument("--poll-interval", type=float, default=0.5)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    return serve_verifier(Path(args.config_dir), poll_interval=args.poll_interval, once=args.once)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
