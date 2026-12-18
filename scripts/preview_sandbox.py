"""One-command isolated sandbox preview for Team Up.

Creates a sanitized copy of the real SQLite database via read-only
``VACUUM INTO``, scrubs credentials and local user-home paths from the copy,
then optionally launches an isolated ``teamupd`` (``TEAMUP_SANDBOX=1``) on a
free loopback port and cleans up on Ctrl+C.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from teamupd.env_sync import windows_no_window_kwargs  # noqa: E402
from trisession.readable_diff import _REDACTED, _SENSITIVE_KEY_RE, redact_secrets_only  # noqa: E402

_USER_HOME_PLACEHOLDER = "[USER_HOME]"
_WINDOWS_HOME_PATH_RE = re.compile(
    r"(?i)\b[A-Za-z]:[\\/]+(?:Users|Documents and Settings)[\\/]+"
    r"[^\\/\s\"'<>|,;)\]}]+(?:[\\/]+[^\s\"'<>|,;)\]}]+)*"
)
_POSIX_HOME_PATH_RE = re.compile(
    r"(?<![\w:])/(?:Users|home)/[^/\s\"'<>|,;)\]}]+(?:/[^\s\"'<>|,;)\]}]+)*"
)
_TEXT_TYPE_MARKERS = ("CHAR", "CLOB", "TEXT", "JSON")
_NUMERIC_TYPE_MARKERS = ("INT", "REAL", "FLOA", "DOUB", "NUM", "BLOB")


def _home_path_regexes() -> tuple[re.Pattern[str], ...]:
    homes: set[str] = set()
    candidates: list[Path] = []
    try:
        candidates.append(Path.home())
        candidates.append(Path.home().resolve())
    except Exception:
        pass
    for env_name in ("USERPROFILE", "HOME"):
        raw = str(os.environ.get(env_name) or "").strip()
        if raw:
            candidates.append(Path(raw))
    for candidate in candidates:
        text = str(candidate).strip()
        if not text or text in ("/", "\\"):
            continue
        homes.add(text)
        try:
            homes.add(str(candidate.resolve()))
        except OSError:
            pass
    patterns: list[re.Pattern[str]] = []
    for home in sorted(homes, key=len, reverse=True):
        normalized = home.replace("\\", "/")
        prefix = "/" if normalized.startswith("/") else ""
        parts = [part for part in normalized.split("/") if part]
        if not parts:
            continue
        body = r"[\\/]+".join(re.escape(part) for part in parts)
        pattern = (
            prefix
            + body
            + r"(?:[\\/]+[^\s\"'<>|,;)\]}]+)*"
        )
        try:
            patterns.append(re.compile(pattern, re.IGNORECASE))
        except re.error:
            continue
    return tuple(patterns)


_HOME_PATH_RES = _home_path_regexes()


def _redact_local_paths(text: str) -> str:
    out = text
    try:
        current_home = str(Path.home())
    except Exception:
        current_home = ""
    if current_home and current_home not in ("/", "\\"):
        home_variants = {current_home, current_home.replace("\\", "/"), current_home.replace("/", "\\")}
        for home in sorted(home_variants, key=len, reverse=True):
            home_pattern = (
                re.escape(home)
                + r"(?=$|[\\/\s\"'<>|,;)\]}])"
                + r"(?:[\\/]+[^\s\"'<>|,;)\]}]+)*"
            )
            flags = re.IGNORECASE if os.name == "nt" else 0
            out = re.sub(home_pattern, _USER_HOME_PLACEHOLDER, out, flags=flags)
    for pattern in _HOME_PATH_RES:
        out = pattern.sub(_USER_HOME_PLACEHOLDER, out)
    out = _WINDOWS_HOME_PATH_RE.sub(_USER_HOME_PLACEHOLDER, out)
    out = _POSIX_HOME_PATH_RE.sub(_USER_HOME_PLACEHOLDER, out)
    return out


def sanitize_sandbox_text(text: str) -> str:
    """Redact credentials and local user-home paths from a single text value."""
    if not isinstance(text, str) or not text:
        return text
    return _redact_local_paths(redact_secrets_only(text))


def _sanitize_json_node(node: Any) -> Any:
    if isinstance(node, Mapping):
        result: dict[str, Any] = {}
        for key, value in node.items():
            clean_key = sanitize_sandbox_text(str(key))
            if (
                isinstance(key, str)
                and _SENSITIVE_KEY_RE.search(key)
                and not isinstance(value, (bool, int, float, type(None)))
            ):
                result[clean_key] = _REDACTED
                continue
            result[clean_key] = _sanitize_json_node(value)
        return result
    if isinstance(node, list):
        return [_sanitize_json_node(item) for item in node]
    if isinstance(node, str):
        return sanitize_sandbox_text(node)
    if isinstance(node, (bool, int, float, type(None))):
        return node
    return sanitize_sandbox_text(str(node))


def sanitize_sandbox_value(text: str) -> str:
    """Sanitize a DB text value, preserving valid JSON structure when possible."""
    if not isinstance(text, str) or not text:
        return text
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return sanitize_sandbox_text(text)
        return json.dumps(_sanitize_json_node(parsed), ensure_ascii=False)
    return sanitize_sandbox_text(text)


def _quote_identifier(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _is_text_column(declared_type: Any) -> bool:
    kind = str(declared_type or "").strip().upper()
    if not kind:
        return True
    if any(marker in kind for marker in _NUMERIC_TYPE_MARKERS):
        return False
    if any(marker in kind for marker in _TEXT_TYPE_MARKERS):
        return True
    return False


def _same_path(left: Path, right: Path) -> bool:
    try:
        if left.exists() and right.exists():
            return os.path.samefile(left, right)
    except OSError:
        pass
    return os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve()))


def _unlink_database_files(path: Path) -> None:
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm"), Path(str(path) + "-journal")):
        try:
            if candidate.exists() and not candidate.is_dir():
                candidate.unlink()
        except OSError:
            pass


def _sanitize_database(dest_db: Path) -> dict[str, Any]:
    conn = sqlite3.connect(str(dest_db), isolation_level=None)
    table_stats: dict[str, dict[str, int]] = {}
    rows_scanned = 0
    rows_sanitized = 0
    fields_sanitized = 0
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("PRAGMA secure_delete = ON")
        table_names = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        try:
            conn.execute("BEGIN IMMEDIATE")
            for table in table_names:
                quoted = _quote_identifier(table)
                columns = conn.execute(f"PRAGMA table_info({quoted})").fetchall()
                # PRAGMA table_info rows: (cid, name, type, notnull, dflt_value, pk)
                pk_names = {str(col[1]) for col in columns if int(col[5] or 0) > 0}
                text_indexes = [
                    index
                    for index, col in enumerate(columns)
                    if str(col[1]) not in pk_names and _is_text_column(col[2])
                ]
                table_rows = 0
                table_rows_sanitized = 0
                table_fields_sanitized = 0
                if not columns:
                    table_stats[table] = {"rows": 0, "rowsSanitized": 0, "fieldsSanitized": 0}
                    continue
                use_rowid = True
                try:
                    rows = conn.execute(f'SELECT rowid AS "__teamup_rowid__", * FROM {quoted}').fetchall()
                except sqlite3.OperationalError:
                    use_rowid = False
                    rows = conn.execute(f"SELECT * FROM {quoted}").fetchall()
                if use_rowid:
                    all_names = ["__teamup_rowid__", *[str(col[1]) for col in columns]]
                else:
                    all_names = [str(col[1]) for col in columns]
                for row in rows:
                    table_rows += 1
                    rows_scanned += 1
                    record = dict(zip(all_names, row))
                    updates: dict[str, str] = {}
                    for index in text_indexes:
                        col_name = str(columns[index][1])
                        value = record.get(col_name)
                        if not isinstance(value, str) or not value:
                            continue
                        sanitized = sanitize_sandbox_value(value)
                        if sanitized != value:
                            updates[col_name] = sanitized
                    if not updates:
                        continue
                    table_rows_sanitized += 1
                    rows_sanitized += 1
                    table_fields_sanitized += len(updates)
                    fields_sanitized += len(updates)
                    set_clause = ", ".join(f"{_quote_identifier(name)} = ?" for name in updates)
                    values = list(updates.values())
                    if use_rowid:
                        conn.execute(
                            f"UPDATE {quoted} SET {set_clause} WHERE rowid = ?",
                            [*values, record["__teamup_rowid__"]],
                        )
                    else:
                        pk_columns = [str(col[1]) for col in columns if str(col[1]) in pk_names]
                        where_clause = " AND ".join(
                            f"{_quote_identifier(name)} = ?" for name in pk_columns
                        )
                        where_values = [record.get(name) for name in pk_columns]
                        conn.execute(
                            f"UPDATE {quoted} SET {set_clause} WHERE {where_clause}",
                            [*values, *where_values],
                        )
                table_stats[table] = {
                    "rows": table_rows,
                    "rowsSanitized": table_rows_sanitized,
                    "fieldsSanitized": table_fields_sanitized,
                }
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        conn.execute("VACUUM")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm", "-journal"):
        leftover = Path(str(dest_db) + suffix)
        try:
            if leftover.exists():
                leftover.unlink()
        except OSError:
            pass
    tables_sanitized = sum(1 for item in table_stats.values() if item["rowsSanitized"] > 0)
    return {
        "tables": table_stats,
        "tablesScanned": len(table_stats),
        "tablesSanitized": tables_sanitized,
        "rowsScanned": rows_scanned,
        "rowsSanitized": rows_sanitized,
        "fieldsSanitized": fields_sanitized,
        "vacuumed": True,
    }


def create_sanitized_sandbox_db(source_db: Path, dest_db: Path) -> dict[str, Any]:
    """Create a sanitized sandbox copy of ``source_db`` at ``dest_db``.

    The source database is opened strictly read-only and copied with
    ``VACUUM INTO``. All text columns in the copy are scrubbed for secrets and
    local user-home paths, followed by ``VACUUM`` to purge residual plaintext.
    The original database is never modified.
    """
    source_path = Path(source_db).expanduser()
    dest_path = Path(dest_db).expanduser()
    if not source_path.exists() or not source_path.is_file():
        raise FileNotFoundError(f"source database does not exist: {source_path}")
    if _same_path(source_path, dest_path):
        raise ValueError("source_db and dest_db must be different files")
    if dest_path.exists() and dest_path.is_dir():
        raise ValueError(f"dest_db is a directory: {dest_path}")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    _unlink_database_files(dest_path)

    def vacuum_into(source: Path, *, read_only: bool) -> None:
        target = source.resolve().as_uri() + "?mode=ro" if read_only else str(source)
        source_conn = sqlite3.connect(target, uri=read_only, isolation_level=None)
        try:
            source_conn.execute("PRAGMA busy_timeout = 5000")
            source_conn.execute("VACUUM INTO ?", (str(dest_path.resolve()),))
        finally:
            source_conn.close()

    try:
        try:
            vacuum_into(source_path, read_only=True)
        except sqlite3.OperationalError:
            _unlink_database_files(dest_path)
            with tempfile.TemporaryDirectory(prefix="teamup-sandbox-source-") as tmp:
                copied_source = Path(tmp) / source_path.name
                shutil.copy2(source_path, copied_source)
                for suffix in ("-wal", "-shm"):
                    companion = Path(str(source_path) + suffix)
                    if companion.is_file():
                        shutil.copy2(companion, Path(str(copied_source) + suffix))
                vacuum_into(copied_source, read_only=False)
    except BaseException:
        _unlink_database_files(dest_path)
        raise

    try:
        stats = _sanitize_database(dest_path)
    except BaseException:
        _unlink_database_files(dest_path)
        raise
    return {
        "sourceDb": str(source_path),
        "destDb": str(dest_path),
        **stats,
    }


def resolve_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _validate_port(port: int | None) -> int:
    if port is None:
        return resolve_free_port()
    value = int(port)
    if value < 1 or value > 65535:
        raise ValueError(f"invalid port: {value}")
    return value


def _default_source_db() -> Path:
    try:
        from teamupd import DEFAULT_DATA_ROOT

        return Path(DEFAULT_DATA_ROOT) / "teamup.sqlite3"
    except Exception:
        env_root = str(os.environ.get("TEAMUP_DATA_ROOT") or "").strip()
        base = Path(env_root).expanduser() if env_root else Path.home() / ".teamup" / "data"
        return base / "teamup.sqlite3"


def prepare_sandbox_dir(source_db: Path, *, sandbox_root: Path | None = None) -> dict[str, Any]:
    root = Path(sandbox_root) if sandbox_root is not None else Path(tempfile.mkdtemp(prefix="teamup-sandbox-"))
    root.mkdir(parents=True, exist_ok=True)
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    dest_db = data_dir / "teamup.sqlite3"
    stats = create_sanitized_sandbox_db(Path(source_db), dest_db)
    return {
        "sandboxDir": str(root),
        "dataDir": str(data_dir),
        "dbPath": str(dest_db),
        "stats": stats,
    }


def sandbox_env(sandbox_root: Path, data_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["TEAMUP_SANDBOX"] = "1"
    env["TEAMUP_DATA_ROOT"] = str(data_dir)
    env["TEAMUP_SESSION_DIR"] = str(Path(sandbox_root) / "session")
    env["TEAMUP_SOUND_NOTIFY"] = "0"
    env["TEAMUP_QUOTA_PROVIDER"] = "none"
    env["TEAMUP_KEEP_AWAKE"] = "0"
    existing_pythonpath = str(env.get("PYTHONPATH") or "")
    src_text = str(SRC_ROOT)
    env["PYTHONPATH"] = src_text if not existing_pythonpath else (src_text + os.pathsep + existing_pythonpath)
    return env


def fetch_ops_status(base_url: str, *, timeout: float = 2.0) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/api/ops/status"
    with urllib.request.urlopen(url, timeout=timeout) as response:
        raw = response.read()
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    if not isinstance(payload, dict):
        raise ValueError("unexpected /api/ops/status payload")
    return payload


def _status_reports_sandbox(payload: Mapping[str, Any] | None) -> bool:
    if not isinstance(payload, Mapping):
        return False
    candidates: list[Any] = [
        payload,
        payload.get("statusCard"),
        payload.get("card"),
        payload.get("status"),
    ]
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        if candidate.get("sandboxMode") is True or candidate.get("sandbox_mode") is True:
            return True
    return False


def wait_for_sandbox_ready(
    base_url: str,
    *,
    proc: subprocess.Popen[Any] | None = None,
    timeout: float = 30.0,
    poll_interval: float = 0.25,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.0, float(timeout))
    last_error = ""
    while True:
        if proc is not None:
            code = proc.poll()
            if code is not None:
                raise RuntimeError(f"teamupd exited before sandbox was ready (exit {code})")
        try:
            payload = fetch_ops_status(base_url, timeout=1.5)
            if _status_reports_sandbox(payload):
                return payload
            last_error = "status did not report sandboxMode=true"
        except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
            last_error = str(exc)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"sandbox daemon did not become ready: {last_error}")
        time.sleep(min(max(0.01, poll_interval), remaining))


def _read_log_tail(path: Path, limit: int = 2000) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace")
    return text[-limit:].strip()


def run_sandbox_forever(source_db: Path, *, port: int, timeout: float = 30.0) -> int:
    prepared = prepare_sandbox_dir(source_db)
    sandbox_root = Path(prepared["sandboxDir"])
    data_dir = Path(prepared["dataDir"])
    log_path = sandbox_root / "teamupd.log"
    proc: subprocess.Popen[Any] | None = None
    log_handle = None
    try:
        env = sandbox_env(sandbox_root, data_dir)
        cmd = [
            sys.executable,
            "-m",
            "teamupd",
            "--data-dir",
            str(data_dir),
            "--port",
            str(port),
        ]
        log_handle = open(log_path, "wb")
        proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            **windows_no_window_kwargs(),
        )
        log_handle.close()
        log_handle = None
        base_url = f"http://127.0.0.1:{port}"
        try:
            wait_for_sandbox_ready(base_url, proc=proc, timeout=timeout)
        except Exception as exc:
            tail = _read_log_tail(log_path)
            detail = f"{exc}" + (f"\n{tail}" if tail else "")
            raise RuntimeError(detail) from exc
        print(f"Preview URL: {base_url}/", flush=True)
        print(f"PID: {proc.pid}", flush=True)
        while True:
            exit_code = proc.poll()
            if exit_code is not None:
                tail = _read_log_tail(log_path)
                raise RuntimeError(
                    f"teamupd exited unexpectedly (exit {exit_code})" + (f"\n{tail}" if tail else "")
                )
            time.sleep(0.25)
    except KeyboardInterrupt:
        print("Stopping sandbox preview...", file=sys.stderr, flush=True)
        return 0
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
        if log_handle is not None:
            try:
                log_handle.close()
            except Exception:
                pass
        shutil.rmtree(sandbox_root, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="preview_sandbox",
        description="Create a sanitized Team Up sandbox database and optionally launch an isolated preview daemon.",
    )
    parser.add_argument(
        "--source-db",
        type=Path,
        default=None,
        help="Source teamup.sqlite3 (default: current Team Up data directory database)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Loopback port for the sandbox daemon (default: random free port)",
    )
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="Only create the sanitized sandbox directory and print JSON without launching teamupd",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    source_db = Path(args.source_db).expanduser() if args.source_db is not None else _default_source_db()
    try:
        port = _validate_port(args.port)
        if args.prepare_only:
            prepared = prepare_sandbox_dir(source_db)
            payload = {
                "ok": True,
                "mode": "prepare-only",
                "port": port,
                "previewUrl": f"http://127.0.0.1:{port}/",
                **prepared,
            }
            sys.stdout.buffer.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            sys.stdout.buffer.flush()
            return 0
        return run_sandbox_forever(source_db, port=port)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        payload = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) + "\n"
        sys.stderr.buffer.write(payload.encode("utf-8"))
        sys.stderr.buffer.flush()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
