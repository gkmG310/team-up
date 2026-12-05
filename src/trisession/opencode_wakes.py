"""Private OpenCode bridge reservations in the coordinator's existing SQLite ledger."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from trisession.adapters import HostBridgeAdapter
from trisession.core import TERMINAL_TASK_STATES


def read_record(db, delivery_id):
    row = db.execute(
        "SELECT record_json FROM opencode_wakes WHERE delivery_id = ?", (delivery_id,),
    ).fetchone()
    return json.loads(row[0]) if row else None


def reserve(db, record):
    delivery_id = record["delivery_id"]
    old = read_record(db, delivery_id)
    if old:
        if old["request_sha256"] != record["request_sha256"]:
            return {"status": "conflict"}
        return {"status": "observed", "record": old}

    receipt = record["receipt"]
    attempt = db.execute(f"""
        SELECT a.state FROM attempts a
        JOIN tasks t ON t.task_id = a.task_id
        JOIN branches b ON b.task_id = a.task_id AND b.role = a.role
                            AND b.current_attempt = a.attempt_no
        JOIN bindings s ON s.role = b.session_key AND s.host = a.target_host
                       AND s.session_id = a.target_session_id
                       AND COALESCE(s.generation, '0') = COALESCE(a.binding_generation, '0')
        WHERE a.delivery_id = ? AND a.dispatch_id = ? AND a.task_id = ?
          AND a.attempt_no = ? AND a.target_host = ? AND a.target_session_id = ?
          AND b.harness = 'opencode' AND s.account = ? AND s.workspace = ?
          AND COALESCE(s.revoked_at, '') = '' AND s.verified = '1'
          AND COALESCE(b.pause_state, '') != 'pending'
          AND COALESCE(t.cancel_state, '') NOT IN ('requested', 'confirmed')
          AND t.status NOT IN {(*TERMINAL_TASK_STATES, 'paused', 'cancel_requested')}
    """, (delivery_id, receipt["dispatch_id"], receipt["task_id"],
          str(receipt["attempt_no"]), receipt["host"], receipt["session_id"],
          receipt["account"], receipt["workspace"])).fetchone()
    if not attempt or attempt[0] != "delivering":
        return {"status": "attempt_inactive"}
    pending = db.execute(
        "SELECT 1 FROM opencode_wakes WHERE host = ? AND session_id = ? AND state = 'unknown'",
        (receipt["host"], receipt["session_id"]),
    ).fetchone()
    if pending:
        return {"status": "previous_unknown"}
    db.execute("""
        INSERT INTO opencode_wakes(delivery_id, host, session_id, state, record_json)
        VALUES (?, ?, ?, 'unknown', ?)
    """, (delivery_id, receipt["host"], receipt["session_id"], json.dumps(record)))
    return {"status": "reserved"}


def commit(db, record):
    old = read_record(db, record["delivery_id"])
    if not old or old["state"] != "unknown" or old["request_sha256"] != record["request_sha256"]:
        return {"status": "conflict"}
    expected = old["receipt"]
    proof = record.get("receipt") or {}
    coverage = (record.get("native") or {}).get("coverage") or {}
    if (proof.get("command_sha256") != expected.get("command_sha256")
            or coverage.get("baseline_seq") != expected.get("native_baseline_seq")
            or HostBridgeAdapter._normalize_opencode_dispatch(expected, record)["state"] != "delivered"):
        return {"status": "proof_unverified"}
    db.execute(
        "UPDATE opencode_wakes SET state = 'submitted', record_json = ? WHERE delivery_id = ?",
        (json.dumps(record), record["delivery_id"]),
    )
    return {"status": "saved"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("state_dir", type=Path)
    args = parser.parse_args()
    request = json.load(sys.stdin)
    mode = request["operation"]
    if mode not in ("read", "reserve", "commit"):
        raise ValueError("invalid journal operation")
    path = (args.state_dir / "synthetic" / "hub.sqlite3").resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + ("?mode=ro" if mode == "read" else "?mode=rw"),
                                 uri=True, timeout=3.0)) as db:
        if mode == "read":
            print(json.dumps(read_record(db, request["deliveryId"])))
            return
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            handler = reserve if mode == "reserve" else commit
            response = handler(db, request["record"])
        print(json.dumps(response))


if __name__ == "__main__":
    main()
