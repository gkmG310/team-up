"""Antigravity targeted wake via official agentapi CLI with SQLite atomic reservation."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable

def _default_agentapi() -> Path:
    return Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi.bat"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS antigravity_wakes ("
        "delivery_id TEXT PRIMARY KEY, "
        "target_sha TEXT NOT NULL, "
        "content_sha TEXT NOT NULL, "
        "state TEXT NOT NULL, "
        "reserved_at REAL NOT NULL, "
        "sent_at REAL, "
        "exit_code INTEGER, "
        "stdout_sha TEXT, "
        "send_count INTEGER NOT NULL DEFAULT 0)"
    )
    return conn


def _read_row(conn: sqlite3.Connection, delivery_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT delivery_id, target_sha, content_sha, state, reserved_at, "
        "sent_at, exit_code, stdout_sha, send_count "
        "FROM antigravity_wakes WHERE delivery_id = ?",
        (delivery_id,),
    ).fetchone()
    if not row:
        return None
    keys = (
        "delivery_id", "target_sha", "content_sha", "state", "reserved_at",
        "sent_at", "exit_code", "stdout_sha", "send_count",
    )
    return dict(zip(keys, row, strict=True))


_CMD_METACHARS = set('&|<>^%\r\n"')


def _assert_safe_batch_arg(name: str, value: str) -> None:
    if any(ch in _CMD_METACHARS for ch in value):
        raise ValueError(f"参数 {name} 包含 cmd.exe 危险元字符，拒绝通过批处理执行")


def default_sender(target_id: str, title: str, content: str,
                   agentapi_path: Path | None = None,
                   timeout: float | None = None) -> tuple[int, str]:
    exe = agentapi_path or _default_agentapi()
    if str(exe).lower().endswith((".bat", ".cmd")):
        _assert_safe_batch_arg("target_id", target_id)
        _assert_safe_batch_arg("title", title)
        _assert_safe_batch_arg("content", content)
    proc = subprocess.run(
        [str(exe), "send-message", f"--title={title}", "--", target_id, content],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, proc.stdout or ""


def recover(db_path: Path, delivery_id: str) -> dict[str, Any]:
    """Read-only recovery of a previous wake record without re-sending."""
    if not db_path.exists():
        return {"status": "not_found", "record": None}
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)) as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='antigravity_wakes'"
            ).fetchone()
            if not tbl:
                return {"status": "schema_missing", "record": None}
            rec = _read_row(conn, delivery_id)
    except sqlite3.Error:
        return {"status": "db_unreadable", "record": None}
    return {"status": "recovered" if rec else "not_found", "record": rec}


def dispatch_wake(
    db_path: Path,
    delivery_id: str,
    target_id: str,
    content: str,
    *,
    title: str = "",
    sender: Callable[[str, str, str], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Atomically reserve delivery_id and dispatch once via official agentapi."""
    if not delivery_id or not target_id or not content:
        raise ValueError("delivery_id, target_id, and content are required")
    target_sha = _sha256(target_id)
    content_sha = _sha256(content)
    msg_title = title or f"trisession {delivery_id}"

    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = _read_row(conn, delivery_id)
        if existing is not None:
            conn.execute("COMMIT")
            if existing["target_sha"] == target_sha and existing["content_sha"] == content_sha:
                if existing["state"] == "precheck_failed":
                    return {"status": "replayed_precheck_failed", "record": existing}
                if existing["state"] in ("send_failed", "send_uncertain"):
                    return {"status": "replayed_failed_receipt", "record": existing}
                if existing["state"] == "reserved":
                    return {"status": "reserved_unknown", "record": existing}
                if existing["state"] == "sent":
                    return {"status": "replayed_original_receipt", "record": existing}
                return {"status": "unknown_state", "record": existing}
            return {"status": "conflict", "send_count": existing["send_count"]}
        conn.execute(
            "INSERT INTO antigravity_wakes "
            "(delivery_id, target_sha, content_sha, state, reserved_at, send_count) "
            "VALUES (?, ?, ?, 'reserved', ?, 0)",
            (delivery_id, target_sha, content_sha, time.time()),
        )
        conn.execute("COMMIT")

        send_fn = sender or default_sender
        try:
            code, stdout = send_fn(target_id, msg_title, content)
        except (FileNotFoundError, ValueError) as exc:
            # 进程尚未启动即失败（文件缺失或参数不安全），可确证未送达（precheck_failed）
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE antigravity_wakes "
                "SET state = 'precheck_failed', sent_at = ?, exit_code = 127, stdout_sha = ?, send_count = 0 "
                "WHERE delivery_id = ?",
                (time.time(), _sha256(str(exc)), delivery_id),
            )
            conn.execute("COMMIT")
            return {"status": "precheck_failed", "record": _read_row(conn, delivery_id)}
        except (subprocess.TimeoutExpired, OSError):
            # 发送结果未知，保持 reserved 状态且绝不自动重发
            return {"status": "reserved_unknown", "record": _read_row(conn, delivery_id)}
        # 注意：进程已实际执行且返回非零退出码时，宿主可能已收到消息，绝不可视为 not_delivered！
        state = "sent" if code == 0 else "send_failed"
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE antigravity_wakes "
            "SET state = ?, sent_at = ?, exit_code = ?, stdout_sha = ?, send_count = 1 "
            "WHERE delivery_id = ?",
            (state, time.time(), code, _sha256(stdout), delivery_id),
        )
        conn.execute("COMMIT")
        return {"status": state, "record": _read_row(conn, delivery_id)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--delivery-id", required=True)
    parser.add_argument("--target-id", default="")
    parser.add_argument("--content", default="")
    parser.add_argument("--title", default="")
    parser.add_argument("--recover", action="store_true")
    args = parser.parse_args(argv)
    if args.recover:
        print(json.dumps(recover(args.db, args.delivery_id), ensure_ascii=False))
        return 0
    result = dispatch_wake(args.db, args.delivery_id, args.target_id, args.content, title=args.title)
    print(json.dumps(result, ensure_ascii=False))
    if result["status"] == "conflict":
        return 3
    if result["status"] in ("reserved_unknown", "unknown_state"):
        return 4
    if result["status"] in ("send_failed", "replayed_failed_receipt", "precheck_failed", "replayed_precheck_failed"):
        return int((result.get("record") or {}).get("exit_code") or 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
