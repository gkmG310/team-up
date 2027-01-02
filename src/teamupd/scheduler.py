"""Background DAG worker dispatcher for Team Up v0.3.0.

Zero polling latency: woken immediately via threading.Event whenever a run is
created/approved/retried or a worker finishes, so downstream DAG cards unlock in <50ms.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace as dc_replace
from datetime import datetime, timezone
import inspect
import ipaddress
import json
import math
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

from trisession.headless_job import JobDrainUnverified, JobLaunchUnstarted
from trisession.readable_diff import redact_secrets_only

from .adapters import get_registry
from .advisor import (
    ADVISOR_PRIORITY_ORDER,
    AdvisorOutcome,
    run_advisor_consult,
    select_advisor_role,
    verify_advisor_cli_contract,
    warm_advisor_contracts,
)
from .artifacts import normalize_artifact_type
from .cli_versions import evaluate_cli_version
from .context_budget import summarize_handoff_context
from .diagnostics import DiagnosticsTracker
from .docker_verify import (
    REMOTE_ISOLATED_VERIFY_ROLES,
    REMOTE_VERIFY_MODE_AUTO,
    REMOTE_VERIFY_MODE_DOCKER,
    REMOTE_VERIFY_MODE_HOST,
    call_isolated_verify_checker,
    capture_checkout_pin,
    configured_remote_verify_mode,
    is_docker_verify_strict,
    probe_remote_verify_readiness,
    required_docker_verify_images,
)
from .mcp_bridge import _fingerprint_scoped_worktree, pull_worker_roles
from .project_memory import VerifiedMemoryStore, extract_memories_from_accepted_run
from .quota_bridge import QuotaAndModelBridge
from .review_committee import (
    build_rework_plan_from_review,
    run_review_committee,
    select_review_roles,
    should_auto_review_turbo,
)
from .risk_review import evaluate_auto_rework_policy
from .runtime import (
    RuntimeAdapter,
    WorktreeHandle,
    _run_git,
    _strip_dot_slash,
    format_scope_mismatch_summary,
    safe_remove_tree_no_follow,
)
from .store import DEFAULT_PER_ROLE_CONCURRENCY, StoreError, TeamUpStore
from .telemetry import record_telemetry_event
from .worker_stream import _TRUNCATION_MARKER
from .workers import (
    HostCliInfo,
    PromptBudgetExceededError,
    WorkerRunOutcome,
    _MAX_PROMPT_CHARS,
    _fit_sections_to_budget,
    build_non_code_prompt_sections,
    build_worker_prompt,
    build_worker_prompt_sections,
    clean_worker_summary,
    discover_host_clis,
    filter_transmitted_mention_ids,
    pack_targeted_mentions,
    run_worker_cli,
)


_HEADLESS_AUTH_SIGNAL_RE = re.compile(
    r"\b401\s+authentication\s+required\b"
    r"|please\s+(?:use|run)\s+/login\b"
    r"|[\"']category[\"']\s*:\s*[\"']auth[\"'][^\r\n]{0,200}\b401\b"
    r"|\b401\b[^\r\n]{0,200}[\"']category[\"']\s*:\s*[\"']auth[\"']",
    re.I,
)
_READ_ONLY_STRONG_SIGNALS = (
    "只读对抗审查",
    "全程只读",
    "read-only review",
    "final verdict",
)
_READ_ONLY_FAILURE_DISCLAIMERS = (
    "权限不足",
    "无法写入",
    "写入失败",
    "环境失败",
    "执行失败",
    "报错",
    "exception",
    "traceback",
    "permission denied",
    "access denied",
    "read-only file system",
    "environment failure",
    "failed to write",
    "cannot write",
    "error:",
)
_READONLY_MISDISPATCH_HINT = (
    "疑似将只读审查误派为 code 卡（已产出只读结论但无代码改动），请改用 artifactType=consult 重新派单"
)
DEFAULT_PULL_WORKER_FIRST_WAIT_SEC = 210
MAX_PULL_WORKER_FIRST_WAIT_SEC = 900


def _effective_pull_worker_first_wait_sec() -> int:
    raw = os.environ.get("TEAMUP_PULL_WORKER_WAIT_SEC")
    if raw is None:
        return DEFAULT_PULL_WORKER_FIRST_WAIT_SEC
    text = str(raw).strip()
    if not text:
        return DEFAULT_PULL_WORKER_FIRST_WAIT_SEC
    try:
        value = int(text)
    except ValueError:
        return DEFAULT_PULL_WORKER_FIRST_WAIT_SEC
    return max(0, min(MAX_PULL_WORKER_FIRST_WAIT_SEC, value))


def _row_field(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _parse_role_list_json(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        items = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        items = parsed if isinstance(parsed, list) else []
    else:
        return []
    out: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if s:
            out.append(s)
    return out


def _parse_iso_epoch_sec(raw: Any) -> float | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _cap_diff_before_redaction(text: str, limit: int = 16384) -> str:
    if len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        text = text[:cut] if cut > 0 else ""
    if text.count("-----BEGIN ") > text.count("-----END "):
        text = text[:text.rfind("-----BEGIN ")]
    return text


def _win_kernel32():
    """Return a private kernel32 WinDLL instance with explicit 64-bit-safe prototypes."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def _is_pid_alive(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        if pid > 0xFFFFFFFF:
            return True
        import ctypes
        from ctypes import wintypes

        k32 = _win_kernel32()
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            # Only ERROR_INVALID_PARAMETER (87) proves the PID does not exist; fail closed on 5/8/other.
            return ctypes.get_last_error() != 87
        try:
            code = wintypes.DWORD(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                # Query failure is indeterminate — never treat as exited.
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # On Linux, treat unreaped zombie processes ('Z') as already exited
    try:
        stat_path = Path(f"/proc/{pid}/stat")
        if stat_path.is_file():
            raw = stat_path.read_text(encoding="ascii", errors="ignore")
            rparen = raw.rfind(")")
            if rparen >= 0:
                fields = raw[rparen + 1:].strip().split()
                if fields and fields[0] == "Z":
                    return False
    except OSError:
        pass
    return True


def _read_windows_start_ticks(pid: int) -> int | None:
    """Read Windows process creation FILETIME as an integer token for PID-reuse detection."""
    if os.name != "nt" or type(pid) is not int or pid <= 0 or pid > 0xFFFFFFFF:
        return None
    import ctypes
    from ctypes import wintypes

    k32 = _win_kernel32()
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        code = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
            return None
        ct = wintypes.FILETIME()
        et = wintypes.FILETIME()
        kt = wintypes.FILETIME()
        ut = wintypes.FILETIME()
        if not k32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
            return None
        return (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
    except Exception:
        return None
    finally:
        k32.CloseHandle(handle)


def _drain_windows_owned_process(
    pid: int | None,
    *,
    expected_start_ticks: int | None = None,
    wait_ms: int = 5000,
) -> tuple[str, list[int]]:
    """Verify creation time, terminate, and confirm exit on the SAME Windows process HANDLE.

    Returns ('gone', []) | ('drained', [pid]) | ('unverified', []).
    Never re-opens by bare PID or invokes taskkill after verification, closing the PID-reuse race.
    """
    if type(pid) is not int or pid <= 0:
        return "gone", []
    if pid > 0xFFFFFFFF:
        return "unverified", []
    if type(wait_ms) is not int or wait_ms < 0 or wait_ms >= 0xFFFFFFFF:
        return "unverified", []
    if pid in (os.getpid(), os.getppid() if hasattr(os, "getppid") else -1):
        return "unverified", []
    if os.name != "nt":
        return "unverified", []
    import ctypes
    from ctypes import wintypes

    # PROCESS_TERMINATE (0x0001) | PROCESS_QUERY_LIMITED_INFORMATION (0x1000) | SYNCHRONIZE (0x00100000)
    access = 0x00101001
    k32 = _win_kernel32()
    handle = k32.OpenProcess(access, False, pid)
    if not handle:
        return ("gone", []) if ctypes.get_last_error() == 87 else ("unverified", [])
    try:
        code = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return "unverified", []
        if code.value != 259:
            return "gone", []
        if type(expected_start_ticks) is not int or expected_start_ticks <= 0:
            return "unverified", []
        ct = wintypes.FILETIME()
        et = wintypes.FILETIME()
        kt = wintypes.FILETIME()
        ut = wintypes.FILETIME()
        if not k32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
            return "unverified", []
        actual = (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
        if actual != expected_start_ticks:
            return "unverified", []
        if not k32.TerminateProcess(handle, 1):
            code2 = wintypes.DWORD(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(code2)) and code2.value != 259:
                return "gone", []
            return "unverified", []
        wait_res = k32.WaitForSingleObject(handle, wait_ms)
        if wait_res != 0:  # WAIT_OBJECT_0
            return "unverified", []
        code3 = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code3)) or code3.value == 259:
            return "unverified", []
        return "drained", [pid]
    except Exception:
        return "unverified", []
    finally:
        k32.CloseHandle(handle)


def _posix_group_inspect(
    pgid: int,
    *,
    expected_sid: int | None = None,
    expected_token: str = "",
    expected_start_ticks: int | None = None,
    worktree_path: str = "",
) -> str:
    """Inspect a POSIX process group and return 'gone' | 'owned_active' | 'unverified_active'.

    Fail-closed invariants:
    - Never infer 'gone' from partial /proc readability; probe os.killpg(pgid, 0) first.
    - Never infer 'owned_active' from numeric PGID/SID coincidence alone; require cross-generation
      proof (TEAMUP_RUN_TOKEN in process environ, verified worktree cwd + sid, or leader startTicks).
    - Never let ps failure or TimeoutExpired leak or default to 'owned_active'.
    """
    if type(pgid) is not int or pgid <= 0:
        return "gone"
    killpg_fn = getattr(os, "killpg", None)
    if killpg_fn is None:
        return "unverified_active"
    try:
        killpg_fn(pgid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "unverified_active"
    except OSError:
        return "unverified_active"

    # Kernel confirmed process group `pgid` exists right now.
    proc_root = Path("/proc")
    if proc_root.is_dir():
        try:
            unreadable_entries = 0
            zombie_members = 0
            live_members: list[tuple[int, int, int | None]] = []  # (pid, sid, start_ticks)
            with os.scandir(proc_root) as it:
                for entry in it:
                    if not entry.name.isdigit():
                        continue
                    try:
                        raw = Path(entry.path, "stat").read_text(encoding="ascii", errors="ignore")
                    except OSError:
                        unreadable_entries += 1
                        continue
                    rparen = raw.rfind(")")
                    if rparen < 0:
                        unreadable_entries += 1
                        continue
                    fields = raw[rparen + 1:].strip().split()
                    if len(fields) < 4:
                        unreadable_entries += 1
                        continue
                    state = fields[0]
                    try:
                        pgrp = int(fields[2])
                        sid = int(fields[3])
                        start_ticks = int(fields[19]) if len(fields) >= 20 else None
                    except ValueError:
                        unreadable_entries += 1
                        continue
                    if pgrp == pgid:
                        if state == "Z":
                            zombie_members += 1
                        else:
                            live_members.append((int(entry.name), sid, start_ticks))
            if not live_members:
                if zombie_members > 0 and unreadable_entries == 0:
                    return "gone"
                return "unverified_active"

            # Leader startTicks mismatch immediately proves PID reuse -> never kill.
            if expected_start_ticks is not None:
                for m_pid, _, m_ticks in live_members:
                    if m_pid == pgid and m_ticks is not None and m_ticks != expected_start_ticks:
                        return "unverified_active"

            # 1) Strongest cross-generation proof: TEAMUP_RUN_TOKEN in /proc/<pid>/environ
            if expected_token:
                expected_env = f"TEAMUP_RUN_TOKEN={expected_token}"
                for m_pid, _, _ in live_members:
                    try:
                        env_raw = Path(f"/proc/{m_pid}/environ").read_bytes()
                    except OSError:
                        continue
                    entries = [seg.decode("utf-8", errors="ignore") for seg in env_raw.split(b"\x00") if seg]
                    if expected_env in entries:
                        return "owned_active"
                    for item in entries:
                        if item.startswith("TEAMUP_RUN_TOKEN=") and item != expected_env:
                            return "unverified_active"

            # 2) Worktree cwd containment (must also match expected_sid when known)
            if worktree_path:
                try:
                    wt_resolved = str(Path(worktree_path).resolve())
                    for m_pid, m_sid, _ in live_members:
                        if expected_sid is not None and m_sid != expected_sid:
                            continue
                        try:
                            cwd = str(Path(f"/proc/{m_pid}/cwd").resolve())
                            if cwd == wt_resolved or cwd.startswith(wt_resolved + os.sep):
                                return "owned_active"
                        except OSError:
                            continue
                except OSError:
                    pass

            # 3) Exact leader startTicks match (same leader generation still alive)
            if expected_start_ticks is not None:
                for m_pid, m_sid, m_ticks in live_members:
                    if m_pid == pgid and m_ticks == expected_start_ticks and (expected_sid is None or m_sid == expected_sid):
                        return "owned_active"

            return "unverified_active"
        except OSError:
            return "unverified_active"

    # Non-Linux POSIX (macOS/BSD): verify via ps; fail-closed on non-zero exit, timeout, or mismatch.
    try:
        res = subprocess.run(
            ["ps", "-ww", "-ax", "-o", "pid=,pgid=,sess=,state="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unverified_active"
    if res.returncode != 0:
        return "unverified_active"

    live_members_ps: list[tuple[int, str]] = []
    zombie_members_ps = 0
    for ln in res.stdout.splitlines():
        parts = ln.split()
        if len(parts) < 4:
            continue
        try:
            m_pid = int(parts[0])
            m_pgid = int(parts[1])
        except ValueError:
            continue
        if m_pgid == pgid:
            if parts[3].startswith("Z"):
                zombie_members_ps += 1
            else:
                live_members_ps.append((m_pid, parts[2]))
    if not live_members_ps:
        return "gone" if zombie_members_ps > 0 else "unverified_active"

    # Verify session field when numeric (reject mismatched numeric session IDs immediately).
    if expected_sid is not None:
        for _, sess_raw in live_members_ps:
            if sess_raw.isdigit() and int(sess_raw) != expected_sid:
                return "unverified_active"

    # Require cross-generation proof via TEAMUP_RUN_TOKEN in `ps eww` environment output.
    if expected_token:
        pid_list = ",".join(str(p) for p, _ in live_members_ps)
        try:
            env_res = subprocess.run(
                ["ps", "eww", "-p", pid_list],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return "unverified_active"
        if env_res.returncode == 0 and f"TEAMUP_RUN_TOKEN={expected_token}" in (env_res.stdout or ""):
            return "owned_active"
    return "unverified_active"


def terminate_pids(pids: list[int], *, pgids: list[int] | None = None) -> bool:
    """Terminate tracked worker processes/groups and return True iff all targets are confirmed drained."""
    own_pid = os.getpid()
    parent_pid = os.getppid() if hasattr(os, "getppid") else -1
    valid = [p for p in pids if type(p) is int and p > 0 and p != own_pid and p != parent_pid]
    explicit_pgids = [g for g in (pgids or []) if type(g) is int and g > 0]
    if not valid and not explicit_pgids:
        return True
    if os.name == "nt":
        for pid in valid:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass
        return not any(_is_pid_alive(pid) for pid in valid)

    import signal as _signal

    sigterm = getattr(_signal, "SIGTERM", 15)
    sigkill = getattr(_signal, "SIGKILL", 9)
    own_pgid = None
    try:
        if hasattr(os, "getpgrp"):
            own_pgid = os.getpgrp()
    except OSError:
        own_pgid = None

    # Snapshot isolated process-group leaders (pgid == pid != own_pgid) AND explicit verified pgids
    # BEFORE signaling so surviving grandchildren still receive SIGKILL even after the leader exits.
    pgid_targets: set[int] = {g for g in explicit_pgids if g != own_pgid}
    pid_targets: list[int] = []
    for pid in valid:
        if pid in pgid_targets:
            continue
        pgid = None
        if hasattr(os, "getpgid") and hasattr(os, "killpg"):
            try:
                pgid = os.getpgid(pid)
            except OSError:
                pgid = None
        if pgid is not None and pgid == pid and pgid > 0 and pgid != own_pgid:
            pgid_targets.add(pgid)
        else:
            pid_targets.append(pid)

    def _group_alive(pgid: int) -> bool:
        return _posix_group_inspect(pgid, expected_sid=pgid) != "gone"

    for pgid in pgid_targets:
        try:
            os.killpg(pgid, sigterm)
        except OSError:
            pass
    for pid in pid_targets:
        try:
            os.kill(pid, sigterm)
        except OSError:
            pass

    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if not any(_group_alive(pg) for pg in pgid_targets) and not any(_is_pid_alive(p) for p in pid_targets):
            return True
        time.sleep(0.05)

    for pgid in pgid_targets:
        if _group_alive(pgid):
            try:
                os.killpg(pgid, sigkill)
            except OSError:
                pass
    for pid in pid_targets:
        if _is_pid_alive(pid):
            try:
                os.kill(pid, sigkill)
            except OSError:
                pass

    kill_deadline = time.monotonic() + 1.5
    while time.monotonic() < kill_deadline:
        if not any(_group_alive(pg) for pg in pgid_targets) and not any(_is_pid_alive(p) for p in pid_targets):
            return True
        time.sleep(0.05)
    return not any(_group_alive(pg) for pg in pgid_targets) and not any(_is_pid_alive(p) for p in pid_targets)


def _drain_orphaned_dispatch_process_core(item: dict[str, Any]) -> tuple[bool, list[int]]:
    """Fail-closed orphan process drain verification before recovery/handoff/retry."""
    pid = item.get("pid")
    pgid = item.get("pgid")
    proc_meta = item.get("procMeta") if isinstance(item.get("procMeta"), dict) else {}
    meta_state = str(proc_meta.get("state") or "")
    worktree_path = str(item.get("worktreePath") or proc_meta.get("workspace") or "")
    pid_int = pid if type(pid) is int and pid > 0 else None
    pgid_int = pgid if type(pgid) is int and pgid > 0 else None

    if proc_meta.get("identityConflict") is True:
        # Conflicting cross-generation identity recorded: fail closed, never kill PID.
        return False, []
    meta_pid = proc_meta.get("pid")
    if pid is not None and meta_pid not in (None, "") and str(meta_pid) != str(pid):
        # SQL/JSON PID conflict: never probe or unlock using either conflicting side.
        return False, []
    meta_pgid = proc_meta.get("pgid")
    if pgid is not None and meta_pgid not in (None, "") and str(meta_pgid) != str(pgid):
        # SQL/JSON PGID conflict: never probe or unlock using either conflicting side.
        return False, []
    if proc_meta.get("isolated") is True and meta_state != "drained" and not (os.name == "nt" and pid_int is not None):
        from .docker_verify import cleanup_isolated_container, is_valid_isolated_container_name

        if not is_valid_isolated_container_name(proc_meta.get("containerName")):
            return False, []
        if not cleanup_isolated_container(str(proc_meta["containerName"])):
            return False, []
    if meta_state == "cleanup_pending":
        from .docker_verify import is_valid_isolated_container_name

        if not (proc_meta.get("isolated") is True and is_valid_isolated_container_name(proc_meta.get("containerName"))):
            return False, []
    if meta_state == "launching" and pid_int is None and pgid_int is None:
        # Subprocess launch was initiated, but PID/PGID registration never completed:
        # fail closed so recovery never resumes concurrent writes over an unknown live child.
        return False, []
    if proc_meta.get("procDrainUnverified") is True:
        if pid_int is None and pgid_int is None:
            # Host child process drain failed before PID/PGID registration: fail closed.
            return False, []
        if os.name == "nt":
            # Windows Job Object drain failure cannot be disproven or blindly killed by parent PID alone.
            return False, []
    if meta_state == "drained" and pid_int is None and pgid_int is None:
        return True, []
    if pid_int is None and pgid_int is None:
        if proc_meta.get("pid") not in (None, "") or proc_meta.get("pgid") not in (None, ""):
            # JSON-only process identity with NULL SQL pid/pgid: fail closed instead of assuming gone.
            return False, []
        return True, []

    if os.name == "nt":
        if pid_int is None:
            # Partial legacy record (pid missing, pgid set): fail closed instead of assuming gone.
            return False, []
        expected_start_ticks = proc_meta.get("startTicks") if type(proc_meta.get("startTicks")) is int else None
        run_token = str(proc_meta.get("runToken") or "").strip()
        from trisession.headless_job import wait_in_process_headless_job_drain

        job_state = wait_in_process_headless_job_drain(
            pid=pid_int,
            start_ticks=expected_start_ticks,
            run_token=run_token,
        )
        if job_state == "unverified":
            return False, []
        if job_state == "drained":
            if proc_meta.get("isolated") is True:
                from .docker_verify import cleanup_isolated_container, is_valid_isolated_container_name

                if not is_valid_isolated_container_name(proc_meta.get("containerName")):
                    return False, []
                if not cleanup_isolated_container(str(proc_meta["containerName"])):
                    return False, []
            return True, []
        win_outcome, killed = _drain_windows_owned_process(pid_int, expected_start_ticks=expected_start_ticks)
        if win_outcome in ("gone", "drained"):
            if proc_meta.get("isolated") is True:
                from .docker_verify import cleanup_isolated_container, is_valid_isolated_container_name

                if not is_valid_isolated_container_name(proc_meta.get("containerName")):
                    return False, killed
                if not cleanup_isolated_container(str(proc_meta["containerName"])):
                    return False, killed
            return True, killed
        # Unverified (access denied, query error, missing startTicks, recycled PID, or timeout): hold lock!
        return False, []

    own_pid = os.getpid()
    parent_pid = os.getppid() if hasattr(os, "getppid") else -1
    own_pgid = os.getpgrp() if hasattr(os, "getpgrp") else None
    target_pgid = pgid_int or pid_int
    if target_pgid in (own_pid, parent_pid, own_pgid):
        # Recycled PID/PGID collides with current daemon/parent: never kill, hold unverified!
        return False, []

    # Mixed generation check: if pid and pgid disagree (e.g. legacy partial write), check both fail-closed.
    if pid_int is not None and pgid_int is not None and pid_int != pgid_int:
        return False, []

    expected_sid = proc_meta.get("sid") if type(proc_meta.get("sid")) is int else pgid_int
    expected_token = str(proc_meta.get("runToken") or "")
    expected_start_ticks = proc_meta.get("startTicks") if type(proc_meta.get("startTicks")) is int else None
    state = _posix_group_inspect(
        target_pgid,
        expected_sid=expected_sid,
        expected_token=expected_token,
        expected_start_ticks=expected_start_ticks,
        worktree_path=worktree_path,
    )
    if state == "gone":
        if pid_int is not None and pid_int != target_pgid and _is_pid_alive(pid_int):
            return False, []
        if proc_meta.get("isolated") and proc_meta.get("containerName"):
            from .docker_verify import cleanup_isolated_container

            if not cleanup_isolated_container(str(proc_meta["containerName"])):
                return False, []
        return True, []
    if state == "owned_active":
        drained = terminate_pids([pid_int] if pid_int else [], pgids=[target_pgid])
        if proc_meta.get("isolated") and proc_meta.get("containerName"):
            from .docker_verify import cleanup_isolated_container

            if not cleanup_isolated_container(str(proc_meta["containerName"])):
                return False, [target_pgid]
        return drained, [target_pgid]
    # Unverified active process (e.g. recycled PID in unrelated session or no ownership proof):
    # Do NOT blindly kill; keep dispatch held for manual verification.
    return False, []


def drain_orphaned_dispatch_process(item: dict[str, Any]) -> tuple[bool, list[int]]:
    """Fail-closed orphan process drain verification, plus post-drain isolated cwd cleanup.

    Shared by daemon restart recovery AND online retry/cancel/rework drain paths so orphaned
    `teamup-cwd-*` temp launch directories are reclaimed ONLY after drain is physically verified.
    """
    drained, killed = _drain_orphaned_dispatch_process_core(item)
    if drained:
        _cleanup_orphaned_isolated_cwd(item)
    return drained, killed


def _cleanup_orphaned_isolated_cwd(item: dict[str, Any]) -> None:
    """Remove an orphaned `teamup-cwd-*` temp launch dir ONLY after orphan process drain is verified."""
    proc_meta = item.get("procMeta")
    if isinstance(proc_meta, str) and proc_meta.strip():
        try:
            proc_meta = json.loads(proc_meta)
        except ValueError:
            proc_meta = None
    if not isinstance(proc_meta, dict):
        return
    if not str(proc_meta.get("targetWorkspace") or "").strip() and not proc_meta.get("isolated"):
        return
    ws_raw = str(proc_meta.get("workspace") or "").strip()
    if not ws_raw:
        return
    try:
        ws_path = Path(ws_raw)
        if not ws_path.name.startswith(("teamup-cwd-", "teamup-iso-snap-")) or ws_path.is_symlink():
            return
        tmp_root = Path(tempfile.gettempdir()).resolve()
        if ws_path.resolve().parent != tmp_root:
            return
        if ws_path.is_dir():
            safe_remove_tree_no_follow(ws_path)
    except OSError:
        return


class DispatchScheduler:
    """Pulls DAG-ready cards from TeamUpStore and executes them concurrently across free roles."""

    def __init__(
        self,
        store: TeamUpStore,
        runtime: RuntimeAdapter,
        data_root: Path,
        *,
        quota_bridge: QuotaAndModelBridge | None = None,
        clis: dict[str, HostCliInfo] | None = None,
        worker_runner: Callable[..., Any] | None = None,
        advisor_runner: Callable[..., AdvisorOutcome] | None = None,
        advisor_contract_verifier: Callable[[HostCliInfo], tuple[bool, str]] | None = None,
        advisor_timeout_sec: int = 60,
        review_runner: Callable[..., dict[str, Any]] | None = None,
        incarnation_id: str = "",
        max_concurrency: int = 12,
        per_role_concurrency: int = DEFAULT_PER_ROLE_CONCURRENCY,
        fast_crash_window_sec: float = 600.0,
        fast_crash_threshold: int = 2,
        cooldown_sec: float = 900.0,
        start_paused: bool = False,
        keep_awake: Any | None = None,
        diagnostics: DiagnosticsTracker | None = None,
        sandbox_mode: bool | None = None,
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.diagnostics = diagnostics if diagnostics is not None else DiagnosticsTracker()
        self.sandbox_mode = (
            str(os.environ.get("TEAMUP_SANDBOX") or "").strip().lower() in ("1", "true", "yes")
            if sandbox_mode is None else bool(sandbox_mode)
        )
        self.data_root = Path(data_root)
        self.worktrees_root = self.data_root / "worktrees"
        if not self.sandbox_mode:
            self.worktrees_root.mkdir(parents=True, exist_ok=True)
        self.quota_bridge = quota_bridge or QuotaAndModelBridge()
        if clis is not None:
            self._clis = dict(clis)
            self._adapters = {a.role: a for a in get_registry().all_adapters(include_disabled=True)}
            self._discovery_gen = get_registry().generation()
        else:
            self._clis, self._adapters, self._discovery_gen = get_registry().discover_snapshot_versioned()
        self._publish_rev: int = 0
        self._probe_seq: int = 0
        self._published_probe_seq: int = 0
        self._custom_clis = clis is not None
        self._worker_runner = worker_runner or run_worker_cli
        try:
            _wr_sig = inspect.signature(self._worker_runner)
            _wr_params = _wr_sig.parameters
            _has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in _wr_params.values())
            self._worker_runner_accepts_adapter = "adapter" in _wr_params or _has_var_kw
            self._worker_runner_accepts_prompt_sections = "prompt_sections" in _wr_params or _has_var_kw
            self._worker_runner_accepts_read_only = "read_only" in _wr_params or _has_var_kw
            _on_pid_param = _wr_params.get("on_pid")
            _has_explicit_on_pid = _on_pid_param is not None
            _requires_on_pid = (
                _on_pid_param is not None
                and _on_pid_param.default is inspect.Parameter.empty
                and _on_pid_param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            )
            self._worker_runner_requires_on_pid = _requires_on_pid
            # Prefer explicit parameter declaration: legacy `runner(cli, *, on_pid=None, **kwargs)` without
            # explicit `on_proc_meta` keeps receiving `on_pid`; default `run_worker_cli` declares both and
            # gets single-write `on_proc_meta`.
            self._worker_runner_accepts_proc_meta = (
                "on_proc_meta" in _wr_params
                or (_has_var_kw and not _has_explicit_on_pid)
            )
        except (TypeError, ValueError):
            self._worker_runner_accepts_adapter = False
            self._worker_runner_accepts_prompt_sections = False
            self._worker_runner_accepts_read_only = False
            self._worker_runner_accepts_proc_meta = False
            self._worker_runner_requires_on_pid = False
        self._advisor_runner = advisor_runner or run_advisor_consult
        self._advisor_contract_verifier = advisor_contract_verifier
        self._advisor_timeout_sec = max(15, int(advisor_timeout_sec))
        self._review_runner = review_runner or run_review_committee
        self._custom_review_runner = review_runner is not None
        self.incarnation_id = incarnation_id
        self.max_concurrency = max(1, int(max_concurrency))
        self.per_role_concurrency = max(1, int(per_role_concurrency))
        self._fast_crash_window_sec = float(fast_crash_window_sec)
        self._fast_crash_threshold = max(1, int(fast_crash_threshold))
        self._cooldown_sec = float(cooldown_sec)

        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._drain_cond = threading.Condition(self._lock)
        self._draining = False
        self._drain_reason = ""
        self._drain_started_at: float | None = None
        self._drain_reload = False
        self._active_threads: dict[str, threading.Thread] = {}
        self._pending_dispatches: set[str] = set()
        self._unsettled_dispatches: dict[str, str] = {}
        self._settlement_retries_inflight: set[str] = set()
        self._last_settlement_error: str = ""
        self._inflight_claims: int = 0
        self._active_dispatch_roles: dict[str, str] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._role_fast_crashes: dict[str, list[float]] = {}
        self._role_cooldown_until: dict[str, tuple[float, str]] = {}
        self._iso_requeue_cooldown: dict[tuple[str, str], float] = {}
        self._iso_requeue_cooldown_sec: float = 5.0
        self._dispatch_reliability: dict[str, dict[str, Any]] = {}
        self._handoff_context: dict[tuple[str, str], dict[str, Any]] = {}
        self._review_locks_guard = threading.Lock()
        self._review_locks: dict[str, threading.Lock] = {}
        self._review_inflight: set[str] = set()
        self._auto_rework_rounds: dict[str, int] = {}
        self._turbo_resume_refs: set[str] = set()
        self._turbo_resume_threads: dict[str, threading.Thread] = {}
        self._turbo_resume_retry_counts: dict[str, int] = {}
        self._loop_thread: threading.Thread | None = None
        self._admission_paused = bool(start_paused)
        self._keep_awake = keep_awake
        self.keep_awake = keep_awake
        self._keep_awake_active = False
        self._keep_awake_state_lock = threading.Lock()
        self._keep_awake_sync_lock = threading.Lock()
        self._mcp_lease_manager: Any | None = None

    def clis_and_adapters_versioned(self) -> tuple[dict[str, HostCliInfo], dict[str, Any], tuple[int, int]]:
        now = time.monotonic()
        with self._lock:
            out: dict[str, HostCliInfo] = {}
            for role, info in self._clis.items():
                cd = self._role_cooldown_until.get(role)
                if cd and cd[0] > now and info.configured and info.status == "ready":
                    rem = int(cd[0] - now)
                    out[role] = dc_replace(
                        info,
                        status="cooldown",
                        reason=f"短时连续崩溃已熔断（剩余 {rem}s）: {cd[1]}",
                    )
                else:
                    if cd and cd[0] <= now:
                        self._role_cooldown_until.pop(role, None)
                        self._publish_rev += 1
                    out[role] = info
            return out, dict(self._adapters), (self._discovery_gen, self._publish_rev)

    def clis_and_adapters(self) -> tuple[dict[str, HostCliInfo], dict[str, Any]]:
        out, adapters, _ = self.clis_and_adapters_versioned()
        return out, adapters

    def clis(self) -> dict[str, HostCliInfo]:
        out, _, _ = self.clis_and_adapters_versioned()
        return out

    def refresh_clis(self) -> dict[str, HostCliInfo]:
        with self._lock:
            self._probe_seq += 1
            my_probe = self._probe_seq
        reg = get_registry()
        fresh_clis, fresh_adapters, gen = reg.discover_snapshot_versioned()
        with self._lock:
            # Generation + probe-order fence: publish only if this matches current config gen
            # AND is either a newer config gen or a newer probe than the last publication.
            if gen == reg.generation() and (
                gen > self._discovery_gen
                or (gen == self._discovery_gen and my_probe > self._published_probe_seq)
            ):
                self._clis = fresh_clis
                self._adapters = fresh_adapters
                self._discovery_gen = gen
                self._published_probe_seq = my_probe
                self._publish_rev += 1
        return self.clis()

    @staticmethod
    def _is_fast_infra_crash(outcome: Any) -> bool:
        if outcome is None or outcome.completed:
            return False
        rc = str(outcome.reason_code or "")
        infra_reason = (
            rc.startswith("headless_cli_exit_")
            or rc in ("headless_launch_failed", "headless_sandbox_failed", "headless_cli_failed",
                      "headless_quota_exceeded", "headless_auth_failed", "headless_provider_turn_failed")
        )
        return infra_reason and float(outcome.elapsed_sec or 0.0) < 30.0 and int(outcome.fs_changes or 0) <= 2

    def _record_role_outcome(
        self,
        role: str,
        outcome: Any,
        *,
        project_id: str = "",
        task_ref: str = "",
        turn: int = 0,
        has_custom_override: bool = False,
        dispatch_id: str = "",
        cancel_ev: threading.Event | None = None,
    ) -> bool:
        """Update per-role fast-crash circuit breaker. Returns True if this outcome is a fast infra crash."""
        if (dispatch_id or cancel_ev is not None) and self._is_dispatch_fenced(dispatch_id, cancel_ev):
            return False
        # Only turn-0 default-config crashes count as host-level fast infra crashes
        fast_crash = (turn == 0) and (not has_custom_override) and self._is_fast_infra_crash(outcome)
        now = time.monotonic()
        tripped_reason = ""
        with self._lock:
            if (dispatch_id or cancel_ev is not None) and self._is_dispatch_fenced(dispatch_id, cancel_ev):
                return False
            if not fast_crash:
                if outcome is not None:
                    if outcome.completed:
                        self._role_fast_crashes.pop(role, None)
                        cleared_cd = self._role_cooldown_until.pop(role, None)
                        if cleared_cd is not None:
                            self._publish_rev += 1
                    elif float(outcome.elapsed_sec or 0.0) >= 30.0:
                        self._role_fast_crashes.pop(role, None)
                return False
            hist = [ts for ts in self._role_fast_crashes.get(role, []) if now - ts <= self._fast_crash_window_sec]
            hist.append(now)
            self._role_fast_crashes[role] = hist
            if len(hist) >= self._fast_crash_threshold:
                detail = self._best_summary(outcome)[:180] or str(outcome.reason_code or "fast_crash")
                self._role_cooldown_until[role] = (now + self._cooldown_sec, detail)
                self._role_fast_crashes[role] = []
                self._publish_rev += 1
                tripped_reason = detail
        if tripped_reason:
            dur_lbl = f"{int(self._cooldown_sec // 60)} 分钟" if self._cooldown_sec >= 60 else f"{int(self._cooldown_sec)} 秒"
            try:
                self.store.emit_event(
                    kind="worker_blocked",
                    project_id=project_id,
                    task_ref=task_ref,
                    sender_role=role,
                    text=f"{role} 连续短时崩溃，自动熔断 {dur_lbl}: {tripped_reason}",
                    meta={"role": role, "cooldownSeconds": int(self._cooldown_sec)},
                )
            except Exception:
                pass
        return True

    @staticmethod
    def _normalize_headless_auth_outcome(outcome: Any) -> Any:
        if outcome is None or outcome.completed:
            return outcome
        rc = str(outcome.reason_code or "")
        if rc and rc != "headless_cli_failed" and not rc.startswith("headless_cli_exit_"):
            return outcome
        text = "\n".join(
            str(getattr(outcome, attr, "") or "")
            for attr in ("summary", "stdout_tail", "stderr_tail")
        )
        if _HEADLESS_AUTH_SIGNAL_RE.search(text):
            try:
                outcome.reason_code = "headless_auth_failed"
            except Exception:
                return dc_replace(outcome, reason_code="headless_auth_failed")
        return outcome

    @staticmethod
    def _is_readonly_review_summary(summary: str, *, outcome: Any = None) -> bool:
        if outcome is not None and not bool(getattr(outcome, "completed", False)):
            return False
        text = (summary or "").strip().lower()
        if not text:
            return False
        if any(bad in text for bad in _READ_ONLY_FAILURE_DISCLAIMERS):
            return False
        if any(sig in text for sig in _READ_ONLY_STRONG_SIGNALS):
            return True
        return "只读审查" in text and "未修改任何文件" in text

    def _finish_readonly_misdispatch(
        self,
        dispatch_id: str,
        job: dict[str, Any],
        outcome: Any,
        *,
        session_id: str = "",
        stats: dict[str, Any] | None = None,
    ) -> None:
        try:
            with self.store._tx() as (conn, _pending):
                conn.execute(
                    "UPDATE tasks SET max_attempts = MIN(max_attempts, ?) WHERE run_id = ? AND card_id = ?",
                    (int(job.get("attempt") or 1), job["runId"], job["cardId"]),
                )
        except Exception:
            pass
        self._clear_handoff(job["runId"], job["cardId"])
        self._finish_dispatch(
            dispatch_id,
            passed=False,
            reason_code="headless_no_project_changes",
            exit_code=getattr(outcome, "exit_code", None),
            session_id=session_id or str(getattr(outcome, "session_id", "") or ""),
            actual_model=str(getattr(outcome, "actual_model", "") or ""),
            summary=_READONLY_MISDISPATCH_HINT,
            stats=stats if stats is not None else self._build_stats(outcome),
            is_infra_crash=False,
        )

    @staticmethod
    def _best_summary(outcome: Any) -> str:
        if outcome is None:
            return ""
        if (outcome.summary or "").strip():
            cleaned = clean_worker_summary(redact_secrets_only(str(outcome.summary).strip()), max_chars=600)
            if cleaned:
                return cleaned
        # Prefer cleaned stdout lines before stderr so CLI harness warnings don't mask output
        fallback_lines: list[str] = []
        for tail in (outcome.stdout_tail, outcome.stderr_tail):
            if not tail or not tail.strip():
                continue
            raw_tail = tail
            if len(raw_tail) >= 3072 and "\n" in raw_tail:
                # Drop leading truncated fragment from fixed-window tail slicing
                raw_tail = raw_tail.split("\n", 1)[1]
            cleaned = clean_worker_summary(
                redact_secrets_only(raw_tail.strip()),
                max_chars=max(len(raw_tail), 4096),
            )
            all_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
            plain_lines = [ln for ln in all_lines if not ln.startswith("{")]
            if plain_lines:
                return "\n".join(plain_lines[-4:])[:600]
            if all_lines and not fallback_lines:
                fallback_lines = all_lines[-4:]
        return "\n".join(fallback_lines)[:600] if fallback_lines else ""

    @staticmethod
    def _build_stats(
        outcome: Any,
        *,
        salvaged: bool = False,
        early_stopped: bool = False,
        advisor_consult: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if outcome is None:
            st_empty: dict[str, Any] = {}
            if salvaged:
                st_empty["salvaged"] = True
            if early_stopped:
                st_empty["earlyStopped"] = True
            if advisor_consult:
                st_empty["advisorConsult"] = dict(advisor_consult)
            return st_empty
        st: dict[str, Any] = {
            "elapsedSec": outcome.elapsed_sec,
            "cpuSeconds": outcome.cpu_seconds,
            "outputBytes": outcome.output_bytes,
            "fsChanges": outcome.fs_changes,
            "stdoutTail": (outcome.stdout_tail or "")[-3072:],
            "stderrTail": (outcome.stderr_tail or "")[-3072:],
        }
        if salvaged:
            st["salvaged"] = True
        ext_sec = getattr(outcome, "extended_sec", None)
        if ext_sec is not None and float(ext_sec) > 0:
            st["extendedSec"] = round(float(ext_sec), 1)
        if early_stopped or getattr(outcome, "early_stopped", False):
            st["earlyStopped"] = True
        if advisor_consult:
            st["advisorConsult"] = dict(advisor_consult)
        return st

    @staticmethod
    def _truncate_handoff(text: str, max_chars: int) -> str:
        text = redact_secrets_only(text)
        if len(text) <= max_chars:
            return text
        return text[: max_chars - 3].rstrip() + "..."

    def _capture_handoff(
        self,
        job: dict[str, Any],
        handle: WorktreeHandle,
        *,
        reason_code: str,
        verify_failure: dict[str, Any] | None,
    ) -> None:
        """Snapshot a failed worktree as bounded, redacted feedback before mounts detach."""
        def run_git(op: str, repo: Path, *args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            ok = False
            try:
                proc = _run_git(repo, *args, **kwargs)
                ok = proc.returncode == 0
                return proc
            finally:
                if self.diagnostics is not None:
                    try:
                        self.diagnostics.record_slow_op(
                            kind="git",
                            op=op,
                            duration_ms=(time.perf_counter() - started) * 1000.0,
                            ok=ok,
                        )
                    except Exception:
                        pass

        try:
            if not self.runtime.has_worktree_changes(handle):
                return
            wt = handle.worktree_dir
            base = handle.effective_base or handle.base_commit
            approved = [
                p.replace("\\", "/").removesuffix("/**").rstrip("/")
                for p in job["paths"] if isinstance(p, str) and p.strip()
            ]
            if not approved:
                return
            approved_folded = {p.casefold() for p in approved}
            mount_exact = {
                _strip_dot_slash(m.replace("\\", "/")).rstrip("/").casefold()
                for m in handle.linked_mounts if m and _strip_dot_slash(m.replace("\\", "/")).rstrip("/")
            }
            mount_prefixes = tuple(m + "/" for m in mount_exact)

            def excluded(rel: str) -> bool:
                low = rel.replace("\\", "/").casefold()
                allowed = "*" in approved_folded or any(
                    low == path or low.startswith(path.rstrip("/") + "/") for path in approved_folded
                )
                return (
                    not allowed or not low or low == ".teamup" or low.startswith(".teamup/")
                    or low in mount_exact or low.startswith(mount_prefixes)
                    or low.endswith(".pyc") or "__pycache__/" in low
                )

            pathspec = ["."] if "*" in approved_folded else approved.copy()
            for rel in (".teamup", *sorted(mount_exact)):
                if rel:
                    pathspec.extend((f":(exclude){rel}", f":(exclude){rel}/**"))
            stat_proc = run_git(
                "diff_stat", wt, "diff", "--no-color", "--stat", base, "--", *pathspec, check=False, timeout=5.0,
            )
            diff_proc = run_git(
                "diff", wt, "diff", "--no-color", "--unified=3", base, "--", *pathspec, check=False, timeout=5.0,
            )
            diff_stat = stat_proc.stdout if stat_proc.returncode == 0 else ""
            unified_diff = diff_proc.stdout if diff_proc.returncode == 0 else ""

            untracked_proc = run_git(
                "ls-files", wt, "ls-files", "--others", "--exclude-standard", "-z", check=False, timeout=3.0,
            )
            untracked = [
                rel.replace("\\", "/") for rel in (untracked_proc.stdout or "").split("\0")
                if not excluded(rel)
            ] if untracked_proc.returncode == 0 else []
            if untracked:
                suffix = "Untracked: " + ", ".join(untracked[:10])
                if len(untracked) > 10:
                    suffix += f" (+{len(untracked) - 10})"
                diff_stat = (diff_stat.rstrip() + "\n" + suffix).strip()
            for rel in untracked:
                if len(unified_diff) >= 2500:
                    break
                try:
                    proc = run_git(
                        "diff_no_index", wt, "diff", "--no-index", "--no-color", "--unified=3", "--", "/dev/null", rel,
                        check=False, timeout=3.0,
                    )
                    if proc.returncode in (0, 1) and proc.stdout:
                        unified_diff += ("\n" if unified_diff else "") + proc.stdout
                except Exception:
                    continue
            unified_diff = _cap_diff_before_redaction(unified_diff)

            verify_summary = ""
            if verify_failure:
                check = redact_secrets_only(str(verify_failure.get("checkName") or "verify"))[:80]
                exit_code = verify_failure.get("exitCode")
                preview = redact_secrets_only(str(verify_failure.get("outputPreview") or ""))[:700]
                verify_summary = f"{check} (exitCode={exit_code})"
                if preview:
                    verify_summary += f"\n{preview}"
            entry = {
                "taskRef": job["taskRef"],
                "attempt": int(job["attempt"]),
                "role": job["role"],
                "reasonCode": redact_secrets_only(str(reason_code or "failed"))[:120],
                "diffStat": self._truncate_handoff(diff_stat.strip(), 1200),
                "diff": self._truncate_handoff(unified_diff.strip(), 2500),
                "verifyFailure": verify_summary,
                "fullRef": f"teamup task inspect --task {job['taskRef']} --full",
            }
            if not entry["diffStat"] and not entry["diff"]:
                return
            with self._lock:
                self._handoff_context[(job["runId"], job["cardId"])] = entry
        except Exception:
            # Handoff is best-effort; failure settlement and mount cleanup must still proceed.
            return

    @staticmethod
    def _format_handoff(entry: dict[str, Any] | None) -> str:
        if not entry:
            return ""
        summary = summarize_handoff_context(entry, max_chars=1800)
        if not summary:
            return ""
        parts = [
            f"跨 Attempt Warm Handoff（Attempt {entry.get('attempt')} / {entry.get('role')}；"
            "verifyFailure 摘要、git diff --stat、截断统一 diff 已按首行结论预算整理，"
            "当前 worktree 未自动应用这些改动）:",
            summary,
            "请复用上述现场定位根因并继续修复，不要修改批准路径外的文件。",
        ]
        return "\n".join(parts)

    def _clear_handoff(self, run_id: str, card_id: str) -> None:
        with self._lock:
            self._handoff_context.pop((run_id, card_id), None)
            self._iso_requeue_cooldown.pop((str(run_id), str(card_id)), None)

    def _cleanup_terminal_handoffs(self) -> None:
        with self._lock:
            entries = [(key, str(value.get("taskRef") or "")) for key, value in self._handoff_context.items()]
        for (run_id, card_id), task_ref in entries:
            if not task_ref:
                continue
            try:
                detail = self.store.get_run_detail(task_ref)
                card = next((c for c in detail.get("cards", []) if c.get("cardId") == card_id), None)
                if detail.get("status") == "cancelled" or (card and card.get("status") in ("passed", "cancelled")):
                    self._clear_handoff(run_id, card_id)
            except Exception:
                continue

    def start(self) -> None:
        if self.sandbox_mode:
            return
        orphan_jobs = self.store.list_orphaned_dispatches(current_incarnation_id=self.incarnation_id)
        unverified_dispatch_ids: set[str] = set()

        def _drain_and_track(item: dict[str, Any]) -> tuple[bool, list[int]]:
            drained, killed = drain_orphaned_dispatch_process(item)
            if not drained:
                unverified_dispatch_ids.add(str(item.get("dispatchId") or ""))
            return drained, killed

        self.store.recover_orphaned_dispatches(
            is_pid_alive=_is_pid_alive,
            drain_orphan=_drain_and_track,
            current_incarnation_id=self.incarnation_id,
            runtime=self.runtime,
        )
        for item in orphan_jobs:
            did_item = str(item.get("dispatchId") or "")
            if did_item in unverified_dispatch_ids or (did_item and self.store.is_dispatch_drain_held(did_item)):
                continue
            try:
                wt_raw = str(item.get("worktreePath") or "").strip()
                if not wt_raw:
                    continue
                wt = Path(wt_raw)
                if not wt.is_dir():
                    continue
                base_commit = str(item.get("baseCommit") or "HEAD")
                effective_base = base_commit
                inh = _run_git(
                    wt,
                    "log",
                    "--format=%H",
                    "--grep=^teamup: inherit upstream DAG commits$",
                    "-n",
                    "1",
                    f"{base_commit}..HEAD",
                    check=False,
                    timeout=3.0,
                )
                if inh.returncode == 0 and (inh.stdout or "").strip():
                    effective_base = inh.stdout.strip().splitlines()[0].strip()
                handle = WorktreeHandle(
                    repo_path=Path(str(item.get("repoPath") or wt_raw)),
                    worktree_dir=wt,
                    branch_name=str(item.get("branchName") or ""),
                    base_commit=base_commit,
                    effective_base=effective_base,
                    linked_mounts=list(item.get("mountTargets") or []),
                )
                self._capture_handoff(
                    item, handle, reason_code="headless_runner_interrupted", verify_failure=None,
                )
            except Exception:
                continue
        if self._loop_thread and self._loop_thread.is_alive():
            return
        self._stop.clear()
        # Warm advisor CLI contract attestations off the HTTP request thread when using default verifier
        if self._advisor_contract_verifier is None:
            clis_snap = self.clis()
            threading.Thread(
                target=lambda: warm_advisor_contracts(clis_snap),
                name="teamupd-advisor-warm",
                daemon=True,
            ).start()
        self._loop_thread = threading.Thread(target=self._loop, name="teamupd-scheduler", daemon=True)
        self._loop_thread.start()
        self.wake()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        with self._drain_cond:
            self._drain_cond.notify_all()
        mgr = getattr(self, "_mcp_lease_manager", None)
        notify_waiters = getattr(mgr, "wake_waiters", None)
        if callable(notify_waiters):
            try:
                notify_waiters()
            except Exception:
                pass
        with self._lock:
            for ev in self._cancel_events.values():
                ev.set()
            threads = list(self._active_threads.values())
        with self._review_locks_guard:
            threads.extend(list(self._turbo_resume_threads.values()))
        if self._loop_thread:
            self._loop_thread.join(timeout=timeout)
        deadline = time.monotonic() + max(0.5, timeout)
        for t in threads:
            rem = max(0.0, deadline - time.monotonic())
            if rem <= 0:
                break
            if t.is_alive():
                t.join(timeout=rem)
        mgr = getattr(self, "_mcp_lease_manager", None)
        if mgr is not None:
            try:
                mgr.shutdown_all()
            except Exception:
                pass
        self._sync_keep_awake_from_state()

    def wake(self) -> None:
        self._wake.set()

    def is_admission_paused(self) -> bool:
        with self._lock:
            return bool(self._admission_paused)

    def resume_admission(self) -> None:
        with self._lock:
            self._admission_paused = False
        self.wake()

    def _sync_keep_awake_locked(self, total: int) -> None:
        controller = getattr(self, "_keep_awake", None)
        if controller is None:
            return
        setter = getattr(controller, "set_active", None)
        if not callable(setter):
            return
        active = bool(int(total or 0) > 0)
        with self._keep_awake_state_lock:
            if active == self._keep_awake_active:
                return
        try:
            setter(active)
        except Exception:
            return
        with self._keep_awake_state_lock:
            self._keep_awake_active = active

    def _sync_keep_awake(self, total: int) -> None:
        with self._keep_awake_sync_lock:
            self._sync_keep_awake_locked(total)

    def _sync_keep_awake_from_state(self) -> None:
        if getattr(self, "_keep_awake", None) is None:
            return
        with self._keep_awake_sync_lock:
            try:
                with self._lock:
                    total = int(self._active_work_counts_locked().get("total") or 0)
            except Exception:
                return
            self._sync_keep_awake_locked(total)

    def _active_work_counts_locked(self) -> dict[str, int]:
        self._active_threads = {
            dispatch_id: thread
            for dispatch_id, thread in self._active_threads.items()
            if thread.is_alive()
        }
        live_active_threads = set(self._active_threads)
        with self._review_locks_guard:
            reviews = len(self._review_inflight)
            self._turbo_resume_threads = {
                task_ref: thread
                for task_ref, thread in self._turbo_resume_threads.items()
                if thread.is_alive()
            }
            turbo_merges = len(set(self._turbo_resume_threads) | set(self._turbo_resume_refs))
        mcp_leases = 0
        mgr = getattr(self, "_mcp_lease_manager", None)
        if mgr is not None:
            try:
                mcp_leases = max(0, int(mgr.active_count() or 0))
            except Exception:
                mcp_leases = 0
        workers = len(
            live_active_threads | self._pending_dispatches | set(self._unsettled_dispatches)
        ) + self._inflight_claims + mcp_leases
        return {
            "workers": workers,
            "reviews": reviews,
            "turboMerges": turbo_merges,
            "mcpLeases": mcp_leases,
            "total": workers + reviews + turbo_merges,
        }

    def active_work_counts(self) -> dict[str, int]:
        with self._lock:
            return self._active_work_counts_locked()

    def active_counts(self) -> dict[str, int]:
        return self.active_work_counts()

    def is_draining(self) -> bool:
        with self._lock:
            return self._draining

    def drain_status(self) -> dict[str, Any]:
        with self._lock:
            draining = self._draining
            reload_requested = self._drain_reload
            reason = self._drain_reason
            started_at = self._drain_started_at
        return {
            "draining": draining,
            "reload": reload_requested,
            "reason": reason,
            "startedAt": started_at,
            "active": self.active_work_counts(),
        }

    def begin_drain(self, *, reason: str = "", reload: bool = False) -> dict[str, Any]:
        with self._drain_cond:
            if not self._draining:
                self._draining = True
                self._drain_started_at = time.time()
                self._drain_reason = str(reason or "")
            elif reason:
                self._drain_reason = str(reason)
            self._drain_reload = self._drain_reload or bool(reload)
        mgr = getattr(self, "_mcp_lease_manager", None)
        notify_waiters = getattr(mgr, "wake_waiters", None)
        if callable(notify_waiters):
            try:
                notify_waiters()
            except Exception:
                pass
        return self.drain_status()

    def cancel_drain(self) -> dict[str, Any]:
        with self._drain_cond:
            self._draining = False
            self._drain_reload = False
            self._drain_reason = ""
            self._drain_started_at = None
            self._drain_cond.notify_all()
        self.wake()
        mgr = getattr(self, "_mcp_lease_manager", None)
        notify_waiters = getattr(mgr, "wake_waiters", None)
        if callable(notify_waiters):
            try:
                notify_waiters()
            except Exception:
                pass
        return self.drain_status()

    def wait_until_drained(
        self,
        timeout: float | None = None,
        *,
        extra_active_fn: Callable[[], int] | None = None,
    ) -> bool:
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        while not self._stop.is_set():
            try:
                extra = max(0, int(extra_active_fn() or 0)) if extra_active_fn is not None else 0
            except Exception:
                return False
            with self._drain_cond:
                if not self._draining or self._stop.is_set():
                    return False
                active = self._active_work_counts_locked()["total"] + extra
                if active == 0:
                    return True
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                wait_for = remaining
                if extra_active_fn is not None:
                    wait_for = 0.1 if wait_for is None else min(wait_for, 0.1)
                self._drain_cond.wait(timeout=wait_for)
        return False

    def mark_cancelled(self, dispatch_ids: list[str] | None = None) -> None:
        if dispatch_ids:
            with self._lock:
                for did in dispatch_ids:
                    ev = self._cancel_events.get(did)
                    if ev is None:
                        ev = threading.Event()
                        self._cancel_events[did] = ev
                    ev.set()
        self._cleanup_terminal_handoffs()
        self.wake()
        mgr = getattr(self, "_mcp_lease_manager", None)
        notify_waiters = getattr(mgr, "wake_waiters", None)
        if callable(notify_waiters):
            try:
                notify_waiters()
            except Exception:
                pass

    @contextmanager
    def _discovery_fence(self, expected_token: tuple[int, int]):
        """Serialize SQLite claim/unclaimable writes against refresh_clis() publication."""
        expected_gen, expected_pub = expected_token
        with self._lock:
            reg_gen = get_registry().generation()
            valid = (
                self._discovery_gen == expected_gen
                and self._publish_rev == expected_pub
                and (self._custom_clis or reg_gen == expected_gen)
            )
            yield valid

    @staticmethod
    def _outdated_roles(clis: dict[str, HostCliInfo]) -> set[str]:
        return {
            role for role, info in clis.items()
            if evaluate_cli_version(role, info.version)["blocked"] is True
        }

    @classmethod
    def _compatible_ready_roles(cls, clis: dict[str, HostCliInfo]) -> set[str]:
        outdated = cls._outdated_roles(clis)
        pull_roles = pull_worker_roles()
        return {
            role for role, info in clis.items()
            if info.configured and info.status == "ready" and role not in outdated and role not in pull_roles
        }

    def _configured_roles_versioned(self) -> tuple[set[str], tuple[int, int]]:
        with self._lock:
            snap = dict(self._clis)
            token = (self._discovery_gen, self._publish_rev)
        return self._compatible_ready_roles(snap), token

    def _configured_roles(self) -> set[str]:
        roles, _ = self._configured_roles_versioned()
        return roles

    def _ready_roles(self) -> set[str]:
        return self._compatible_ready_roles(self.clis())

    def _role_priority(
        self,
        role: str,
        reliability_map: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[float, int]:
        # Combine normalized remaining quota (0..1) and 7-day Bayesian pass rate (0..1)
        try:
            quota_raw = float(self.quota_bridge.role_quota_score(role))
        except Exception:
            quota_raw = 50.0
        if not math.isfinite(quota_raw):
            quota_raw = 50.0
        quota_norm = max(0.0, min(1.0, quota_raw / 100.0))
        rel_source = reliability_map if reliability_map is not None else self._dispatch_reliability
        rel_entry = (rel_source or {}).get(role) or {}
        try:
            rel_raw = float(rel_entry.get("score", 2.0 / 3.0))
        except Exception:
            rel_raw = 2.0 / 3.0
        if not math.isfinite(rel_raw):
            rel_raw = 2.0 / 3.0
        rel_norm = max(0.0, min(1.0, rel_raw))
        if quota_norm <= 0.02:
            # Keep exhausted roles strictly below healthy roles while breaking ties by reliability
            combined = round(quota_norm * 0.2 + rel_norm * 0.001, 6)
        else:
            combined = round(0.55 * quota_norm + 0.45 * rel_norm, 6)
        adapter = get_registry().get(role)
        prio_rank = adapter.capabilities.priority_rank if adapter is not None else 90
        return (-combined, prio_rank)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=1.5)
            self._wake.clear()
            if self._stop.is_set():
                break
            self._dispatch_available()

    def _run_deferred_turbo_accept(self, task_ref: str) -> None:
        try:
            if self._stop.is_set():
                return
            detail = self.store.get_run_detail(task_ref)
            if (
                detail
                and detail.get("approvalMode") == "turbo"
                and detail.get("status") == "ready_to_accept"
                and int(detail.get("failedCount") or 0) == 0
                and int(detail.get("passedCount") or 0) > 0
                and int(detail.get("passedCount") or 0) == int(detail.get("totalCards") or 0)
            ):
                self._maybe_auto_accept_turbo(detail)
        finally:
            more_pending = False
            with self._review_locks_guard:
                self._turbo_resume_threads.pop(task_ref, None)
                self._turbo_resume_retry_counts.pop(task_ref, None)
                more_pending = bool(self._turbo_resume_refs)
            with self._drain_cond:
                self._drain_cond.notify_all()
            if more_pending and not self._stop.is_set():
                self.wake()
            self._sync_keep_awake_from_state()

    def _schedule_deferred_wake(self, delay: float = 0.25) -> None:
        try:
            timer = threading.Timer(delay, self.wake)
            timer.daemon = True
            timer.start()
        except Exception:
            self.wake()

    def _drain_deferred_turbo_accepts(self) -> None:
        """Spawn bounded, per-task-deduped background lanes for deferred turbo auto-accept gates.

        Runs asynchronously so a replacement review on one task NEVER blocks claiming unrelated ready cards.
        """
        max_resume_lanes = max(2, self.max_concurrency)
        to_spawn: list[str] = []
        abandoned_any = False
        retry_wake_needed = False
        skip_spawn = False
        with self._review_locks_guard:
            # Prune any finished threads defensively
            for ref, th in list(self._turbo_resume_threads.items()):
                if not th.is_alive():
                    self._turbo_resume_threads.pop(ref, None)
            avail_slots = max(0, max_resume_lanes - len(self._turbo_resume_threads))
            if avail_slots <= 0:
                skip_spawn = True
            if not skip_spawn:
                for ref in list(self._turbo_resume_refs):
                    if len(to_spawn) >= avail_slots:
                        break
                    if ref in self._review_inflight or ref in self._turbo_resume_threads:
                        continue
                    self._turbo_resume_refs.discard(ref)
                    t = threading.Thread(
                        target=self._run_deferred_turbo_accept,
                        args=(ref,),
                        name=f"teamup-turbo-resume-{ref[-8:]}",
                        daemon=True,
                    )
                    self._turbo_resume_threads[ref] = t
                    to_spawn.append(ref)
                threads_to_start = [(ref, self._turbo_resume_threads[ref]) for ref in to_spawn]
                # Start while holding the guard so _active_work_counts_locked can never observe a
                # discarded ref paired with a not-yet-alive (unstarted) turbo thread.
                for ref, t in threads_to_start:
                    try:
                        t.start()
                    except Exception:
                        self._turbo_resume_threads.pop(ref, None)
                        attempts = int(self._turbo_resume_retry_counts.get(ref, 0)) + 1
                        if attempts >= 3:
                            self._turbo_resume_retry_counts.pop(ref, None)
                            abandoned_any = True
                        else:
                            self._turbo_resume_retry_counts[ref] = attempts
                            self._turbo_resume_refs.add(ref)
                            retry_wake_needed = True
                    else:
                        self._turbo_resume_retry_counts.pop(ref, None)
        self._sync_keep_awake_from_state()
        if skip_spawn:
            return
        if abandoned_any:
            with self._drain_cond:
                self._drain_cond.notify_all()
        if retry_wake_needed and not self._stop.is_set():
            self._schedule_deferred_wake()

    def _settle_worker_start_failure(self, dispatch_id: str, summary: str) -> bool:
        with self._drain_cond:
            if dispatch_id in self._settlement_retries_inflight:
                return False
            self._settlement_retries_inflight.add(dispatch_id)
            self._pending_dispatches.discard(dispatch_id)
            self._unsettled_dispatches[dispatch_id] = summary
            self._drain_cond.notify_all()
        last_error: Exception | None = None
        try:
            for attempt in range(5):
                try:
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code="worker_thread_start_failed",
                        summary=summary,
                        is_infra_crash=True,
                    )
                except Exception as exc:
                    last_error = exc
                    if attempt < 4:
                        time.sleep(0.05)
                    continue
                with self._drain_cond:
                    self._unsettled_dispatches.pop(dispatch_id, None)
                    self._cancel_events.pop(dispatch_id, None)
                    self._active_dispatch_roles.pop(dispatch_id, None)
                    if not self._unsettled_dispatches:
                        self._last_settlement_error = ""
                    self._drain_cond.notify_all()
                self.wake()
                return True
            error_text = str(last_error or "unknown settlement error")
            with self._drain_cond:
                if dispatch_id in self._unsettled_dispatches:
                    self._last_settlement_error = error_text
                self._drain_cond.notify_all()
            print(
                f"[teamupd] worker start settlement failed for {dispatch_id}: {error_text}",
                file=sys.stderr,
            )
            return False
        finally:
            with self._drain_cond:
                self._settlement_retries_inflight.discard(dispatch_id)
                self._drain_cond.notify_all()
            self._sync_keep_awake_from_state()

    def _retry_unsettled_dispatches(self) -> None:
        with self._lock:
            pending = list(self._unsettled_dispatches.items())
        for dispatch_id, summary in pending:
            self._settle_worker_start_failure(dispatch_id, summary)

    def _check_isolated_verify_ready(
        self,
        commands: list[Any] | tuple[Any, ...] | None = None,
    ) -> tuple[bool, str]:
        if configured_remote_verify_mode() == REMOTE_VERIFY_MODE_HOST:
            return True, ""
        checker = getattr(self.runtime, "is_isolated_verify_ready", None)
        if checker is None:
            probe = probe_remote_verify_readiness(commands)
            return bool(probe.get("ok")), str(probe.get("reason") or "")
        return call_isolated_verify_checker(checker, commands)

    def _is_waiting_for_first_pull_worker(
        self,
        run_row: Any,
        task_row: Any,
        *,
        now_ts: float | None = None,
    ) -> bool:
        wait_sec = _effective_pull_worker_first_wait_sec()
        if wait_sec <= 0:
            return False
        try:
            if int(_row_field(task_row, "attempt") or 0) >= 1:
                return False
        except (TypeError, ValueError):
            pass
        eligible = _parse_role_list_json(_row_field(task_row, "eligible_roles_json"))
        if not eligible:
            return False
        excluded = set(_parse_role_list_json(_row_field(task_row, "excluded_roles_json")))
        excluded.update(_parse_role_list_json(_row_field(task_row, "policy_excluded_roles_json")))
        remaining = [role for role in eligible if role not in excluded]
        if not remaining:
            return False
        pull_roles = set(pull_worker_roles())
        first_role = remaining[0]
        if first_role not in pull_roles:
            return False
        if not any(role not in pull_roles for role in remaining[1:]):
            return False
        queued_since = _parse_iso_epoch_sec(_row_field(task_row, "updated_at"))
        if queued_since is None:
            queued_since = _parse_iso_epoch_sec(_row_field(run_row, "created_at"))
        if queued_since is None:
            return False
        now_val = time.time() if now_ts is None else float(now_ts)
        age = now_val - queued_since
        return 0.0 <= age < float(wait_sec)

    def _dispatch_available(self) -> None:
        if self.sandbox_mode:
            return
        mgr = getattr(self, "_mcp_lease_manager", None)
        if mgr is not None:
            try:
                mgr.sweep_expired_leases()
            except Exception:
                pass
        self._retry_unsettled_dispatches()
        # Spawn non-blocking background resume lanes for any deferred turbo gates once their review settles
        self._drain_deferred_turbo_accepts()
        if self.is_draining() or self.is_admission_paused():
            return
        # Only fail cards permanently when NO compatible configured CLI exists (temporary cooldown keeps cards queued),
        # fenced atomically against registry/refresh generation so a concurrent re-enable never fails a card.
        clis_snap, adapters_snap, snap_gen = self.clis_and_adapters_versioned()
        outdated_roles = self._outdated_roles(clis_snap)
        cfg_roles = {
            role for role, cli in clis_snap.items()
            if cli.configured and cli.status in ("ready", "cooldown") and role not in outdated_roles
        }
        self.store.fail_unclaimable_tasks(
            cfg_roles | set(pull_worker_roles()),
            tx_fence=lambda: self._discovery_fence(snap_gen),
            outdated_roles=outdated_roles,
        )
        ready = self._compatible_ready_roles(clis_snap)
        if not ready:
            return
        # Pre-compute role priorities OUTSIDE the SQLite write lock so quota/reliability I/O never blocks DB tx
        try:
            self._dispatch_reliability = self.store.role_recent_reliability(window_days=7)
        except Exception:
            self._dispatch_reliability = {}
        priorities = {role: self._role_priority(role) for role in ready}
        while not self._stop.is_set():
            probe_cache: dict[tuple[str, ...], tuple[bool, str]] = {}
            now_mono = time.monotonic()
            with self._lock:
                if self._draining or self._admission_paused:
                    return
                self._active_threads = {k: t for k, t in self._active_threads.items() if t.is_alive()}
                live_ids = set(self._active_threads)
                counted_ids = live_ids | self._pending_dispatches | set(self._unsettled_dispatches)
                self._active_dispatch_roles = {
                    k: v for k, v in self._active_dispatch_roles.items() if k in counted_ids
                }
                if len(counted_ids) + self._inflight_claims >= self.max_concurrency:
                    return
                extra_active_dispatches = dict(self._active_dispatch_roles)
                expired_iso_keys = [
                    k for k, until in self._iso_requeue_cooldown.items()
                    if until <= now_mono
                ]
                for k in expired_iso_keys:
                    self._iso_requeue_cooldown.pop(k, None)
                active_iso_cooldown_keys = {
                    k for k, until in self._iso_requeue_cooldown.items()
                    if until > now_mono
                }
            # Revalidate discovery generation right before claiming and fence the SQLite write tx atomically.
            cur_clis, cur_adapters, cur_gen = self.clis_and_adapters_versioned()
            if cur_gen != snap_gen:
                clis_snap, adapters_snap, snap_gen = cur_clis, cur_adapters, cur_gen
                ready = self._compatible_ready_roles(clis_snap)
                if not ready:
                    return
                priorities = {role: self._role_priority(role) for role in ready}
            # Pre-probe ONLY claimable ready candidates in queue order outside store._tx() with early stop.
            skip_docker_probe = configured_remote_verify_mode() == REMOTE_VERIFY_MODE_HOST
            if not skip_docker_probe:
                list_ready_fn = getattr(self.store, "list_claimable_ready_candidates", None)
                ready_cands = (
                    list_ready_fn(
                        available_roles=ready,
                        per_role_concurrency=self.per_role_concurrency,
                        max_concurrency=self.max_concurrency,
                        extra_active_dispatches=extra_active_dispatches,
                        exclude_global_cap_roles=REMOTE_ISOLATED_VERIFY_ROLES,
                        skip_card_keys=active_iso_cooldown_keys or None,
                    )
                    if callable(list_ready_fn)
                    else []
                )
                for cand in ready_cands:
                    if cand.get("nonIsolatedRoles"):
                        break
                    if not cand.get("isolatedRoles"):
                        continue
                    if normalize_artifact_type(cand.get("artifactType") or "code") != "code":
                        break
                    cmds = cand.get("verifyCommands") if isinstance(cand.get("verifyCommands"), list) else []
                    try:
                        img_key = tuple(required_docker_verify_images(cmds))
                    except ValueError:
                        continue
                    cached_probe = probe_cache.get(img_key)
                    if cached_probe is None:
                        cached_probe = self._check_isolated_verify_ready(cmds)
                        probe_cache[img_key] = cached_probe
                    if cached_probe[0]:
                        with self._lock:
                            self._iso_requeue_cooldown.pop(
                                (str(cand.get("runId") or ""), str(cand.get("cardId") or "")),
                                None,
                            )
                        break

            def _isolated_verify_filter(run_row: Any, task_row: Any) -> bool:
                run_atype = normalize_artifact_type(
                    run_row["artifact_type"] if "artifact_type" in run_row.keys() else "code"
                )
                if run_atype != "code":
                    return True
                if skip_docker_probe:
                    return True
                raw_cmds = task_row["verify_commands_json"]
                try:
                    cmds = json.loads(raw_cmds) if isinstance(raw_cmds, str) and raw_cmds else []
                except ValueError:
                    cmds = []
                if not isinstance(cmds, list):
                    cmds = []
                try:
                    img_key = tuple(required_docker_verify_images(cmds))
                except ValueError:
                    return False
                cached = probe_cache.get(img_key)
                if cached is None:
                    return False
                return bool(cached[0])

            fenced_stale = {"stale": False}
            claim_reserved = {"yes": False}

            @contextmanager
            def _claim_fence():
                with self._lock:
                    reg_gen = get_registry().generation()
                    ok = (
                        self._discovery_gen == snap_gen[0]
                        and self._publish_rev == snap_gen[1]
                        and (self._custom_clis or reg_gen == snap_gen[0])
                        and not self._draining
                        and not self._admission_paused
                    )
                    if not ok:
                        fenced_stale["stale"] = True
                    else:
                        self._inflight_claims += 1
                        claim_reserved["yes"] = True
                    yield ok

            def _dispatch_card_filter(run_row: Any, task_row: Any) -> bool:
                if (
                    active_iso_cooldown_keys
                    and (str(run_row["run_id"]), str(task_row["card_id"])) in active_iso_cooldown_keys
                ):
                    return False
                if self._is_waiting_for_first_pull_worker(run_row, task_row):
                    return False
                return True

            try:
                job = self.store.claim_next_dispatch(
                    available_roles=ready,
                    role_priority=lambda r: priorities.get(r, (0.0, 90)),
                    incarnation_id=self.incarnation_id,
                    tx_fence=_claim_fence,
                    per_role_concurrency=self.per_role_concurrency,
                    max_concurrency=self.max_concurrency,
                    extra_active_dispatches=extra_active_dispatches,
                    exclude_global_cap_roles=REMOTE_ISOLATED_VERIFY_ROLES,
                    card_filter=_dispatch_card_filter,
                    isolated_verify_filter=_isolated_verify_filter,
                )
            except Exception:
                if claim_reserved["yes"]:
                    with self._drain_cond:
                        if self._inflight_claims > 0:
                            self._inflight_claims -= 1
                        self._drain_cond.notify_all()
                self._sync_keep_awake_from_state()
                raise
            if not job:
                if claim_reserved["yes"]:
                    with self._drain_cond:
                        if self._inflight_claims > 0:
                            self._inflight_claims -= 1
                        self._drain_cond.notify_all()
                self._sync_keep_awake_from_state()
                if fenced_stale["stale"]:
                    # Snapshot advanced during claim; restart selection cleanly on the new generation
                    if not self._custom_clis and get_registry().generation() != self._discovery_gen:
                        self.refresh_clis()
                    continue
                return
            dispatch_id = job["dispatchId"]
            cancel_ev = threading.Event()
            cli_for_job = clis_snap.get(job["role"])
            adapter_for_job = adapters_snap.get(job["role"])
            t = threading.Thread(
                target=self._execute_job,
                args=(job, cancel_ev, cli_for_job, adapter_for_job),
                name=f"teamupd-worker-{job['role']}-{job['cardId']}",
                daemon=True,
            )
            with self._drain_cond:
                # Atomically hand off the inflight reservation to pending registration before t.start()
                # so a concurrent drain counts a claimed-but-not-yet-started worker without a gap.
                if claim_reserved["yes"] and self._inflight_claims > 0:
                    self._inflight_claims -= 1
                self._pending_dispatches.add(dispatch_id)
                self._cancel_events[dispatch_id] = cancel_ev
                self._active_dispatch_roles[dispatch_id] = job["role"]
            self._sync_keep_awake_from_state()
            try:
                t.start()
            except Exception as exc:
                self._settle_worker_start_failure(
                    dispatch_id,
                    f"Failed to start worker thread: {exc}",
                )
                return
            with self._drain_cond:
                self._pending_dispatches.discard(dispatch_id)
                self._active_threads[dispatch_id] = t
                self._drain_cond.notify_all()
            self._sync_keep_awake_from_state()

    def _is_dispatch_fenced(self, dispatch_id: str, cancel_ev: threading.Event | None = None) -> bool:
        """Dual-fact cancellation fence: in-memory cancel event + authoritative SQLite cancel state.

        Fail-closed on missing dispatch id or store read errors so a late callback from a cancelled or
        re-dispatched attempt can never leak progress/events/side effects into a newer round.
        """
        if cancel_ev is not None and cancel_ev.is_set():
            return True
        if not dispatch_id:
            return True
        try:
            cancelled = bool(self.store.is_dispatch_cancelled(dispatch_id))
        except Exception:
            cancelled = True
        if cancelled:
            if cancel_ev is not None:
                cancel_ev.set()
            return True
        return False

    def _is_cancelled(self, dispatch_id: str, cancel_ev: threading.Event) -> bool:
        if self._stop.is_set():
            return True
        return self._is_dispatch_fenced(dispatch_id, cancel_ev)

    def _update_live_progress_fenced(
        self,
        dispatch_id: str,
        cancel_ev: threading.Event,
        progress: dict[str, Any],
        *,
        notify: bool = False,
    ) -> bool:
        if self._is_dispatch_fenced(dispatch_id, cancel_ev):
            return False
        self.store.update_live_progress(dispatch_id, progress, notify=notify)
        return True

    def _cancel_or_interrupt_reason(self, dispatch_id: str, cancel_ev: threading.Event) -> str:
        """Distinguish explicit cancellation (`task_cancelled`) from daemon shutdown (`headless_runner_interrupted`)."""
        if not self._is_dispatch_fenced(dispatch_id, cancel_ev) and not self._stop.is_set():
            return ""
        try:
            if self.store.is_dispatch_cancelled(dispatch_id):
                return "task_cancelled"
        except Exception:
            return "task_cancelled"
        if self._stop.is_set():
            return "headless_runner_interrupted"
        if cancel_ev.is_set():
            return "task_cancelled"
        return "task_cancelled"

    def _finish_dispatch(
        self,
        dispatch_id: str,
        *args: Any,
        _incident_scope: str = "",
        _incident_message: str = "",
        **kwargs: Any,
    ) -> Any:
        try:
            result = self.store.finish_dispatch(dispatch_id, *args, **kwargs)
        except Exception as exc:
            try:
                self.diagnostics.record_incident(
                    scope="internal",
                    category="dispatch_settlement_failed",
                    message=str(exc),
                    context={"dispatchId": dispatch_id},
                )
            except Exception:
                pass
            raise
        passed = kwargs.get("passed", args[0] if args else None)
        reason = str(kwargs.get("reason_code") or "")
        if passed is False and reason not in ("", "task_cancelled", "headless_runner_interrupted"):
            with self._lock:
                role = str(self._active_dispatch_roles.get(dispatch_id) or "")
            scope = _incident_scope
            if not scope and reason in ("worker_thread_start_failed", "internal_error"):
                scope = "internal"
            try:
                self.diagnostics.record_incident(
                    scope=scope,
                    category=reason,
                    message=_incident_message or str(kwargs.get("summary") or reason),
                    role=role,
                    context={"dispatchId": dispatch_id},
                )
            except Exception:
                pass
        return result

    def _execute_job(
        self,
        job: dict[str, Any],
        cancel_ev: threading.Event,
        cli_snap: HostCliInfo | None = None,
        adapter_snap: Any | None = None,
    ) -> None:
        if self.sandbox_mode:
            return
        dispatch_id = job["dispatchId"]
        role = job["role"]
        if cli_snap is None or adapter_snap is None:
            cur_clis, cur_adapters = self.clis_and_adapters()
            if cli_snap is None:
                cli_snap = cur_clis.get(role)
            if adapter_snap is None:
                adapter_snap = cur_adapters.get(role)
        cli = cli_snap
        if cli is None:
            cli = HostCliInfo(role=role, configured=False, exe="", status="missing", reason=f"角色 {role} 已被热重载移除或禁用")
        repo_path = Path(job["project"]["workspace_path"])
        worktree_dir = self.worktrees_root / job["taskRef"] / job["cardId"] / f"a{job['attempt']}-{dispatch_id[-6:]}"
        handle: WorktreeHandle | None = None
        keep_worktree_mounts_detached = False
        last_outcome = None
        any_early_stopped = False
        advisor_info: dict[str, Any] | None = None
        artifact_type = str(job.get("artifactType") or "code").strip().lower()

        try:
            if artifact_type != "code":
                # Non-code artifact path (consult / research / file / controlled_op): no Git worktree required.
                stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev)
                if stop_reason:
                    self._finish_dispatch(dispatch_id, passed=False, reason_code=stop_reason)
                    return
                self.store.mark_dispatch_runtime(dispatch_id, worktree_path="", status="running")
                defaults = self.store.get_setting("model_defaults", {}) or {}
                role_def = defaults.get(role) if isinstance(defaults.get(role), dict) else {}
                ad_default_model = getattr(adapter_snap, "default_model", "") if adapter_snap is not None else ""
                ad_default_effort = getattr(adapter_snap, "default_effort", "") if adapter_snap is not None else ""
                model = job.get("modelOverride") or role_def.get("model") or (ad_default_model or None)
                effort = job.get("effortOverride") or role_def.get("effort") or (ad_default_effort or None)

                def record_non_code_outcome(result: WorkerRunOutcome) -> bool:
                    if artifact_type == "controlled_op":
                        return False
                    fast_crash = self._record_role_outcome(
                        role, result, project_id=job["projectId"], task_ref=job["taskRef"],
                        has_custom_override=bool(job.get("modelOverride") or job.get("effortOverride")),
                        dispatch_id=dispatch_id, cancel_ev=cancel_ev,
                    )
                    has_alt_role = any(r != role for r in (job.get("eligibleRoles") or ()))
                    return fast_crash and has_alt_role

                if not (cli.configured and cli.exe):
                    unavailable = WorkerRunOutcome(
                        completed=False, reason_code="headless_launch_failed", summary=cli.reason or f"执行端 {role} 不可用",
                    )
                    if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                        stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                        if stop_reason == "task_cancelled":
                            self._clear_handoff(job["runId"], job["cardId"])
                        self._finish_dispatch(dispatch_id, passed=False, reason_code=stop_reason)
                        return
                    is_infra_crash = record_non_code_outcome(unavailable)
                    if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                        stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                        if stop_reason == "task_cancelled":
                            self._clear_handoff(job["runId"], job["cardId"])
                        self._finish_dispatch(dispatch_id, passed=False, reason_code=stop_reason)
                        return
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code="readback_required_before_retry" if artifact_type == "controlled_op" else "headless_launch_failed",
                        summary=unavailable.summary,
                        is_infra_crash=is_infra_crash,
                    )
                    return

                peeked_mentions = self.store.peek_queued_messages_for_role(job["taskRef"], role)
                packed_mention_lines, included_mention_ids = pack_targeted_mentions(peeked_mentions)
                mention_pairs_nc = list(zip(included_mention_ids, packed_mention_lines))
                conf_decs = job.get("confirmedDecisions") or []
                art_spec = job.get("artifactSpec") if isinstance(job.get("artifactSpec"), dict) else {}
                non_code_sections = build_non_code_prompt_sections(
                    task_ref=job["taskRef"],
                    card_id=job["cardId"],
                    card_title=job["cardTitle"],
                    card_summary=job["cardSummary"],
                    workspace=repo_path,
                    artifact_type=artifact_type,
                    artifact_spec=art_spec,
                    confirmed_decisions=conf_decs,
                    targeted_mention_entries=mention_pairs_nc,
                    focus_paths=job.get("paths") if isinstance(job.get("paths"), list) else None,
                )
                non_code_memory = self._project_memory_context_block(
                    str(job.get("projectId") or ""),
                    job.get("paths") if isinstance(job.get("paths"), list) else [],
                )
                if non_code_memory:
                    non_code_sections = self._attach_optional_prompt_block(
                        non_code_sections, non_code_memory
                    )
                try:
                    non_code_prompt, _ = _fit_sections_to_budget(
                        non_code_sections, lambda txt: len(txt) <= _MAX_PROMPT_CHARS
                    )
                except PromptBudgetExceededError as exc:
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code="prompt_budget_exceeded",
                        summary=str(exc),
                    )
                    return
                mentions_confirmed = {"done": False}

                def _confirm_mentions_once_nc(
                    transmitted: str | None = None,
                    tx_ids: list[int] | None = None,
                ) -> None:
                    if not mentions_confirmed["done"] and mention_pairs_nc:
                        mentions_confirmed["done"] = True
                        if tx_ids is not None:
                            eff_ids = [mid for mid in tx_ids if isinstance(mid, int) and mid > 0]
                        elif isinstance(transmitted, str):
                            eff_ids = filter_transmitted_mention_ids(transmitted, mention_pairs_nc)
                        else:
                            eff_ids = filter_transmitted_mention_ids(non_code_prompt, mention_pairs_nc)
                        if eff_ids:
                            self.store.confirm_messages_delivered(eff_ids, role=role)

                def _record_proc_meta_nc(meta: dict[str, Any]) -> None:
                    m_state = str(meta.get("state") or "")
                    tx_prompt = meta.get("transmittedPrompt") if isinstance(meta.get("transmittedPrompt"), str) else None
                    tx_mids = meta.get("transmittedMentionIds") if isinstance(meta.get("transmittedMentionIds"), list) else None
                    clean_meta = {
                        k: v for k, v in meta.items()
                        if k not in ("transmittedPrompt", "transmittedMentionIds")
                    }
                    clear_ids = m_state in ("launching", "drained") or (
                        m_state == "cleanup_pending" and not clean_meta.get("procDrainUnverified")
                    )
                    self.store.mark_dispatch_runtime(
                        dispatch_id,
                        pid=None if clear_ids else clean_meta.get("pid"),
                        pgid=None if clear_ids else clean_meta.get("pgid"),
                        proc_meta={**clean_meta, "workerEntered": True},
                        clear_pid=clear_ids,
                    )
                    if m_state == "running":
                        _confirm_mentions_once_nc(tx_prompt, tx_mids)

                def _on_live_progress_nc(p: dict[str, Any]) -> None:
                    if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                        return
                    enriched = {
                        **p,
                        "turn": 1,
                        "phase": str(p.get("phase") or "thinking"),
                        "currentAction": str(p.get("currentAction") or p.get("lastTool") or ""),
                        "toolCallCount": int(p.get("toolCallCount") or 0),
                    }
                    self._update_live_progress_fenced(dispatch_id, cancel_ev, enriched, notify=True)

                stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev)
                if stop_reason:
                    self._finish_dispatch(dispatch_id, passed=False, reason_code=stop_reason)
                    return

                # Stamp workerEntered BEFORE calling _worker_runner so any crash/lost-reply/restart knows external op may have started!
                self.store.mark_dispatch_runtime(
                    dispatch_id,
                    proc_meta={"state": "launching", "workerEntered": True, "phase": "worker"},
                )

                runner_kwargs_nc: dict[str, Any] = {
                    "workspace": repo_path,
                    "prompt": non_code_prompt,
                    "timeout_seconds": job["timeoutSeconds"],
                    "model": model,
                    "effort": effort,
                    "resume_session_id": "",
                    "on_progress": _on_live_progress_nc,
                    "cancel_check": lambda: self._is_cancelled(dispatch_id, cancel_ev),
                }
                if self._worker_runner_accepts_proc_meta:
                    runner_kwargs_nc["on_proc_meta"] = _record_proc_meta_nc
                    if self._worker_runner_requires_on_pid:
                        runner_kwargs_nc["on_pid"] = lambda _pid: None
                else:
                    runner_kwargs_nc["on_pid"] = lambda pid: self.store.mark_dispatch_runtime(dispatch_id, pid=pid)
                if self._worker_runner_accepts_adapter and adapter_snap is not None:
                    runner_kwargs_nc["adapter"] = adapter_snap
                if self._worker_runner_accepts_prompt_sections:
                    runner_kwargs_nc["prompt_sections"] = non_code_sections
                if self._worker_runner_accepts_read_only:
                    runner_kwargs_nc["read_only"] = artifact_type in ("consult", "research")
                outcome = self._normalize_headless_auth_outcome(
                    self._worker_runner(cli, **runner_kwargs_nc)
                )
                last_outcome = outcome
                # Confirm mention delivery ONLY if worker actually launched AND ONLY for mentions surviving intact!
                if outcome.reason_code not in ("headless_launch_failed", "prompt_budget_exceeded") and not self._is_cancelled(dispatch_id, cancel_ev):
                    out_tx = getattr(outcome, "transmitted_prompt", None)
                    out_tx_ids = getattr(outcome, "transmitted_mention_ids", None)
                    _confirm_mentions_once_nc(
                        out_tx if isinstance(out_tx, str) and out_tx != "" else None,
                        out_tx_ids if isinstance(out_tx_ids, list) else None,
                    )
                try:
                    actual_fwd_nc = getattr(outcome, "forward_bytes", None)
                    if outcome.reason_code == "headless_launch_failed":
                        actual_fwd_nc = 0
                    elif actual_fwd_nc is None:
                        actual_fwd_nc = len(non_code_prompt.encode("utf-8"))
                    u_recs = list(getattr(outcome, "usage_records", None) or [])
                    if not u_recs:
                        self.store.record_usage_call(
                            project_id=job["projectId"],
                            task_ref=job["taskRef"],
                            dispatch_id=dispatch_id,
                            attempt=int(job.get("attempt") or 1),
                            turn=1,
                            call_id="t1:call-1",
                            role=role,
                            model=outcome.actual_model or str(model or ""),
                            purpose="discuss" if artifact_type in ("consult", "research") else "implement",
                            granularity="call",
                            source="unknown",
                            precision="unknown",
                            forward_bytes=actual_fwd_nc,
                            unknown_reason="usage_not_reported_by_runner",
                        )
                    else:
                        for ur in u_recs:
                            ur_fwd = 0 if outcome.reason_code == "headless_launch_failed" else getattr(ur, "forward_bytes", None)
                            raw_cid_nc = str(getattr(ur, "call_id", "call-1") or "call-1")
                            inner_turn_nc = max(1, int(getattr(ur, "turn", 1) or 1))
                            self.store.record_usage_call(
                                project_id=job["projectId"],
                                task_ref=job["taskRef"],
                                dispatch_id=dispatch_id,
                                attempt=int(job.get("attempt") or 1),
                                turn=1,
                                call_id=f"r1:t{inner_turn_nc}:{raw_cid_nc}",
                                role=role,
                                model=str(getattr(ur, "model", "") or outcome.actual_model or str(model or "")),
                                purpose="discuss" if artifact_type in ("consult", "research") else str(getattr(ur, "purpose", "implement") or "implement"),
                                input_tokens=getattr(ur, "input_tokens", None),
                                cache_read_tokens=getattr(ur, "cache_read_tokens", None),
                                cache_write_tokens=getattr(ur, "cache_write_tokens", None),
                                output_tokens=getattr(ur, "output_tokens", None),
                                input_includes_cache=getattr(ur, "input_includes_cache", None),
                                is_cumulative=bool(getattr(ur, "is_cumulative", False)),
                                granularity=str(getattr(ur, "granularity", "call") or "call"),
                                source=str(getattr(ur, "source", "unknown") or "unknown"),
                                precision=str(getattr(ur, "precision", "unknown") or "unknown"),
                                cost_amount=getattr(ur, "cost_amount", None),
                                cost_currency=str(getattr(ur, "cost_currency", "") or ""),
                                forward_bytes=ur_fwd,
                                unknown_reason=str(getattr(ur, "unknown_reason", "") or ""),
                            )
                except Exception:
                    pass
                stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev)
                if stop_reason:
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code=stop_reason,
                        stats=self._build_stats(outcome, early_stopped=bool(getattr(outcome, "early_stopped", False))),
                    )
                    return
                fail_rc = outcome.reason_code or "headless_cli_failed"
                if not outcome.completed and artifact_type == "controlled_op" and fail_rc != "task_cancelled":
                    # Never auto-retry an external side effect whose outcome is unknown!
                    fail_rc = "readback_required_before_retry"
                salvaged_nc = False
                partial_nc = ""
                if (
                    not outcome.completed
                    and artifact_type in ("consult", "research")
                    and fail_rc in ("headless_timed_out", "headless_stalled")
                ):
                    from .worker_stream import (
                        _split_stream_frames,
                        detect_authoritative_stream_failure,
                        is_salvageable_consult_prose,
                    )

                    salvage_prefix = "[超时兜底回收 · 已截断请复核]\n"
                    max_body = 8000 - len(salvage_prefix)
                    raw_partial = str(getattr(outcome, "partial_summary", "") or "").strip()
                    cleaned_partial = clean_worker_summary(redact_secrets_only(raw_partial), max_chars=max_body).strip()
                    stderr_str = str(getattr(outcome, "stderr_tail", "") or "")
                    veto_reason = str(getattr(outcome, "salvage_veto_reason", "") or "").strip()
                    if not veto_reason:
                        so_events, _so_plain, so_over = _split_stream_frames(
                            str(getattr(outcome, "stdout_tail", "") or ""), complete=True,
                        )
                        se_events, se_plain, se_over = _split_stream_frames(
                            stderr_str, complete=True,
                        )
                        veto_reason = detect_authoritative_stream_failure(
                            so_events, se_events, se_plain,
                            stdout_oversized_error=so_over, stderr_oversized_error=se_over,
                        )
                    has_traceback = (
                        any(ln.lstrip().startswith("Traceback (most recent call last):") for ln in cleaned_partial.splitlines())
                        or "Traceback (most recent call last):" in stderr_str
                    )
                    if (
                        not veto_reason
                        and not has_traceback
                        and is_salvageable_consult_prose(cleaned_partial, min_chars=200)
                    ):
                        salvaged_nc = True
                        partial_nc = f"{salvage_prefix}{cleaned_partial}"
                nc_passed = bool(outcome.completed or salvaged_nc)
                raw_nc_summary = str(outcome.summary or "").strip()
                final_nc_summary = (
                    partial_nc
                    if salvaged_nc
                    else (raw_nc_summary or (self._PLACEHOLDER_NON_CODE_SUMMARY if outcome.completed else self._best_summary(outcome)))
                )
                delivery_nc_summary = partial_nc if salvaged_nc else raw_nc_summary
                nc_delivery = (
                    {
                        "deliverySummary": delivery_nc_summary,
                        "artifactType": artifact_type,
                        "actualModel": outcome.actual_model or str(model or ""),
                        "changedFiles": [],
                        "diffStats": {"files": 0, "added": 0, "deleted": 0},
                        **({"salvaged": True} if salvaged_nc else {}),
                    }
                    if nc_passed
                    else None
                )
                if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                    stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                    if stop_reason == "task_cancelled":
                        self._clear_handoff(job["runId"], job["cardId"])
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code=stop_reason,
                        stats=self._build_stats(outcome, early_stopped=bool(getattr(outcome, "early_stopped", False))),
                    )
                    return
                is_infra_crash = False if salvaged_nc else record_non_code_outcome(outcome)
                if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                    stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                    if stop_reason == "task_cancelled":
                        self._clear_handoff(job["runId"], job["cardId"])
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code=stop_reason,
                        stats=self._build_stats(outcome, early_stopped=bool(getattr(outcome, "early_stopped", False))),
                    )
                    return
                settled_nc = self._finish_dispatch(
                    dispatch_id,
                    passed=nc_passed,
                    reason_code="completed" if nc_passed else fail_rc,
                    exit_code=outcome.exit_code,
                    session_id=outcome.session_id,
                    actual_model=outcome.actual_model,
                    summary=final_nc_summary,
                    delivery=nc_delivery,
                    is_infra_crash=is_infra_crash,
                    stats=self._build_stats(
                        outcome,
                        salvaged=salvaged_nc,
                        early_stopped=bool(getattr(outcome, "early_stopped", False)),
                    ),
                )
                if nc_passed and isinstance(settled_nc, dict) and not self._is_cancelled(dispatch_id, cancel_ev):
                    self._maybe_auto_accept_turbo(
                        settled_nc,
                        dispatch_id=dispatch_id,
                        cancel_ev=cancel_ev,
                    )
                return

            need_isolated_job = bool(job.get("isolatedVerifyRequired"))
            if need_isolated_job:
                iso_ok, iso_reason = self._check_isolated_verify_ready(job.get("verifyCommands"))
                if not iso_ok:
                    with self._lock:
                        self._iso_requeue_cooldown[(str(job["runId"]), str(job["cardId"]))] = (
                            time.monotonic() + float(self._iso_requeue_cooldown_sec)
                        )
                    self.store.requeue_undelivered_dispatch(
                        dispatch_id,
                        summary=f"下游卡片继承远端提交，Docker 隔离验证运行时不可用，已撤回队列: {iso_reason}",
                    )
                    return
                with self._lock:
                    self._iso_requeue_cooldown.pop((str(job["runId"]), str(job["cardId"])), None)

            try:
                base_commit = job["baseCommit"] or self.runtime.resolve_head_commit(repo_path)
                shared_dirs = job["project"].get("readonlyMounts") or []
                handle = self.runtime.prepare_worktree(
                    repo_path=repo_path,
                    base_commit=base_commit,
                    worktree_dir=worktree_dir,
                    branch_name=job["branchName"],
                    shared_dirs=shared_dirs,
                    upstream_commits=job.get("upstreamCommits") or [],
                )
                self.store.mark_dispatch_runtime(dispatch_id, worktree_path=str(handle.worktree_dir), status="running")
                stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev)
                if stop_reason:
                    if stop_reason == "task_cancelled":
                        self._clear_handoff(job["runId"], job["cardId"])
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code=stop_reason,
                    )
                    if stop_reason == "headless_runner_interrupted" and handle.worktree_dir.exists():
                        try:
                            self.runtime.cleanup_worktree(handle)
                        except Exception:
                            pass
                    return
                rmode_job = configured_remote_verify_mode()
                bind_isolated = bool(
                    job.get("isolatedVerifyRequired") and job.get("verifyCommands")
                    and getattr(self.runtime, "name", "") == "local_worktree"
                )
                if bind_isolated and rmode_job != REMOTE_VERIFY_MODE_HOST:
                    from . import docker_verify as _docker_verify_mod

                    try:
                        handle.checkout_pin = _docker_verify_mod.capture_checkout_pin(
                            handle.worktree_dir, handle.effective_base or base_commit,
                        )
                    except (OSError, ValueError):
                        pin_required = rmode_job == REMOTE_VERIFY_MODE_DOCKER
                        if not pin_required:
                            pin_probe = probe_remote_verify_readiness(
                                job.get("verifyCommands"),
                                mode=rmode_job,
                            )
                            pin_required = (
                                not pin_probe.get("ok")
                                or pin_probe.get("verifyMode") == REMOTE_VERIFY_MODE_DOCKER
                            )
                        if pin_required:
                            self._finish_dispatch(
                                dispatch_id,
                                passed=False,
                                reason_code="isolated_verify_unavailable",
                                summary="无法冻结隔离验测基线",
                            )
                            return
                        handle.checkout_pin = None
                        handle.checkout_pin_deferred_fallback = True
                repo_map_file: Path | None = None
                repo_map_text = ""
                if hasattr(self.runtime, "build_repo_map_text"):
                    try:
                        repo_map_text = self.runtime.build_repo_map_text(handle, job["paths"])
                    except Exception:
                        repo_map_text = ""
                if hasattr(self.runtime, "ensure_repo_map_file"):
                    try:
                        repo_map_file = self.runtime.ensure_repo_map_file(handle, job["paths"])
                    except Exception:
                        repo_map_file = None
            except Exception as exc:
                self._finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code="worktree_prepare_failed",
                    summary=redact_secrets_only(str(exc))[:400],
                )
                return

            # Pick model/effort from card override -> workbench defaults -> adapter declared defaults
            defaults = self.store.get_setting("model_defaults", {}) or {}
            role_def = defaults.get(role) if isinstance(defaults.get(role), dict) else {}
            ad_default_model = getattr(adapter_snap, "default_model", "") if adapter_snap is not None else ""
            ad_default_effort = getattr(adapter_snap, "default_effort", "") if adapter_snap is not None else ""
            model = job.get("modelOverride") or role_def.get("model") or (ad_default_model or None)
            effort = job.get("effortOverride") or role_def.get("effort") or (ad_default_effort or None)

            # Three-stage funnel inside one dispatch:
            # Turn 0: initial work -> verify
            # Turn 1 (Stage 1): warm in-session self-rework -> verify
            # Turn 2 (Stage 2): cross-role read-only advisor consult -> warm in-session patch -> verify (max 1 consult)
            session_id = ""
            handoff_key = (job["runId"], job["cardId"])
            with self._lock:
                prior_handoff = self._handoff_context.get(handoff_key)
                prior_handoff = dict(prior_handoff) if prior_handoff else None
            rework_parts: list[str] = []
            review_fb = str(job.get("reviewFeedback") or "").strip()
            if review_fb:
                rework_parts.append(review_fb)
            if prior_handoff and (int(job["attempt"]) > 1 or prior_handoff.get("reasonCode") == "headless_runner_interrupted"):
                fmt_handoff = self._format_handoff(prior_handoff)
                if fmt_handoff:
                    rework_parts.append(fmt_handoff)
            rework_feedback = "\n\n".join(rework_parts)
            last_verify = None
            verified_commit: dict[str, Any] = {}
            pre_verify_changed: set[str] | None = None
            first_seen_stage: dict[str, str] = {}
            post_verify_fingerprints: dict[str, str] = {}
            salvaged = False
            salvage_origin_rc = ""
            salvage_origin_exit: int | None = None
            advisor_used = False
            project_memory_block = self._project_memory_context_block(
                str(job.get("projectId") or ""),
                job.get("paths") if isinstance(job.get("paths"), list) else [],
            )

            for turn in range(3):
                stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev)
                if stop_reason:
                    if stop_reason == "task_cancelled":
                        self._clear_handoff(*handoff_key)
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code=stop_reason,
                        stats=self._build_stats(last_outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                    )
                    return

                peeked_mentions = (
                    self.store.peek_queued_messages_for_role(job["taskRef"], role)
                    if (cli.configured and cli.exe) else []
                )
                mention_texts, included_mention_ids = pack_targeted_mentions(peeked_mentions)
                mention_pairs_code = list(zip(included_mention_ids, mention_texts))
                mentions_confirmed = {"done": False}

                if need_isolated_job and turn > 0:
                    iso_ok, iso_reason = self._check_isolated_verify_ready(job.get("verifyCommands"))
                    if not iso_ok:
                        self._finish_dispatch(
                            dispatch_id,
                            passed=False,
                            reason_code="isolated_verify_unavailable",
                            summary=f"下游卡片继承远端提交，需 Docker 隔离验证运行时: {iso_reason}",
                        )
                        return

                code_sections = build_worker_prompt_sections(
                    task_ref=job["taskRef"],
                    card_id=job["cardId"],
                    card_title=job["cardTitle"],
                    card_summary=job["cardSummary"],
                    workspace=handle.worktree_dir,
                    exclusive_paths=job["paths"],
                    verify_commands=[] if need_isolated_job else job["verifyCommands"],
                    rework_feedback=rework_feedback,
                    targeted_mention_entries=mention_pairs_code,
                    confirmed_decisions=job.get("confirmedDecisions") or [],
                    repo_map_file=repo_map_file,
                )
                if project_memory_block:
                    code_sections = self._attach_optional_prompt_block(
                        code_sections, project_memory_block
                    )
                try:
                    prompt, _ = _fit_sections_to_budget(
                        code_sections, lambda txt: len(txt) <= _MAX_PROMPT_CHARS
                    )
                except PromptBudgetExceededError as exc:
                    self._clear_handoff(*handoff_key)
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code="prompt_budget_exceeded",
                        summary=str(exc),
                    )
                    return

                def _confirm_mentions_once_code(
                    transmitted: str | None = None,
                    tx_ids: list[int] | None = None,
                ) -> None:
                    if not mentions_confirmed["done"] and mention_pairs_code:
                        mentions_confirmed["done"] = True
                        if tx_ids is not None:
                            eff_ids = [mid for mid in tx_ids if isinstance(mid, int) and mid > 0]
                        elif isinstance(transmitted, str):
                            eff_ids = filter_transmitted_mention_ids(transmitted, mention_pairs_code)
                        else:
                            eff_ids = filter_transmitted_mention_ids(prompt, mention_pairs_code)
                        if eff_ids:
                            self.store.confirm_messages_delivered(eff_ids, role=role)
                live_state: dict[str, Any] = {
                    "last_diff_at": 0.0,
                    "last_push_at": 0.0,
                    "last_fs": -1,
                    "last_phase": "",
                    "diff": {"files": 0, "insertions": 0, "deletions": 0, "changedPaths": []},
                }

                def _on_live_progress(p: dict[str, Any]) -> None:
                    if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                        return
                    now_m = time.monotonic()
                    fs_now = int(p.get("fsChanges") or 0)
                    need_diff = (
                        (now_m - live_state["last_diff_at"]) >= 6.0
                        or (fs_now > live_state["last_fs"] and (now_m - live_state["last_diff_at"]) >= 2.5)
                    )
                    if need_diff and handle is not None:
                        live_state["last_diff_at"] = now_m
                        live_state["last_fs"] = fs_now
                        live_state["diff"] = self.runtime.live_diff_metrics(handle.worktree_dir, handle.linked_mounts)
                    d_m = live_state["diff"]
                    cur_phase = str(p.get("phase") or "thinking")
                    enriched = {
                        **p,
                        "turn": turn,
                        "phase": cur_phase,
                        "currentAction": str(p.get("currentAction") or p.get("lastTool") or ""),
                        "toolCallCount": int(p.get("toolCallCount") or 0),
                        "diffStats": {"files": d_m["files"], "insertions": d_m["insertions"], "deletions": d_m["deletions"]},
                        "changedFiles": d_m["files"],
                        "insertions": d_m["insertions"],
                        "deletions": d_m["deletions"],
                        "changedPaths": d_m["changedPaths"],
                    }
                    phase_changed = cur_phase != live_state["last_phase"]
                    should_push = phase_changed or (now_m - live_state["last_push_at"]) >= 2.5
                    if should_push:
                        live_state["last_push_at"] = now_m
                        live_state["last_phase"] = cur_phase
                    self._update_live_progress_fenced(dispatch_id, cancel_ev, enriched, notify=should_push)

                def _record_proc_meta(meta: dict[str, Any]) -> None:
                    m_state = str(meta.get("state") or "")
                    tx_prompt = meta.get("transmittedPrompt") if isinstance(meta.get("transmittedPrompt"), str) else None
                    tx_mids = meta.get("transmittedMentionIds") if isinstance(meta.get("transmittedMentionIds"), list) else None
                    clean_meta = {
                        k: v for k, v in meta.items()
                        if k not in ("transmittedPrompt", "transmittedMentionIds")
                    }
                    clear_ids = m_state in ("launching", "drained") or (
                        m_state == "cleanup_pending" and not clean_meta.get("procDrainUnverified")
                    )
                    self.store.mark_dispatch_runtime(
                        dispatch_id,
                        pid=None if clear_ids else clean_meta.get("pid"),
                        pgid=None if clear_ids else clean_meta.get("pgid"),
                        proc_meta=clean_meta,
                        clear_pid=clear_ids,
                    )
                    if m_state == "running":
                        _confirm_mentions_once_code(tx_prompt, tx_mids)

                def _run_verify_tracked() -> Any:
                    need_isolated = bool(job.get("isolatedVerifyRequired"))
                    v_kwargs: dict[str, Any] = {
                        "cancel_check": lambda: self._is_cancelled(dispatch_id, cancel_ev),
                    }
                    accepts_isolated = False
                    try:
                        v_sig = inspect.signature(self.runtime.run_verification)
                        has_varkw = any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in v_sig.parameters.values()
                        )
                        if "on_proc_meta" in v_sig.parameters or has_varkw:
                            v_kwargs["on_proc_meta"] = _record_proc_meta
                        accepts_isolated = "isolated" in v_sig.parameters or has_varkw
                    except (TypeError, ValueError):
                        pass
                    if need_isolated:
                        if not accepts_isolated:
                            from .runtime import VerifyResult

                            return VerifyResult(
                                ok=False,
                                passed_count=0,
                                total_count=len(job.get("verifyCommands") or []),
                                reason_code="isolated_verify_unavailable",
                                failure={
                                    "checkName": "isolated-docker-preflight",
                                    "exitCode": -1,
                                    "outputPreview": "runtime does not support isolated verification",
                                },
                            )
                        v_kwargs["isolated"] = True
                        if bind_isolated:
                            from .runtime import VerifyResult

                            verified_commit.clear()
                            cleanup_oos_fn = getattr(self.runtime, "cleanup_benign_out_of_scope", None)
                            if cleanup_oos_fn is not None:
                                cleanup_oos_fn(handle, job["paths"], pre_verify_changed=None)
                            scope = self.runtime.check_scoped_changes(handle, job["paths"])
                            if not scope.ok:
                                return VerifyResult(ok=False, reason_code=scope.reason_code)
                            snapshots: dict[str, str] = {}
                            blobs: dict[str, set[str]] = {}
                            modes: dict[str, str] = {}
                            base = handle.effective_base or handle.base_commit
                            rmode_v = configured_remote_verify_mode()
                            if not base:
                                return VerifyResult(ok=False, reason_code="isolated_verify_unavailable")
                            if rmode_v != REMOTE_VERIFY_MODE_HOST and handle.checkout_pin is None:
                                if not (
                                    rmode_v == REMOTE_VERIFY_MODE_AUTO
                                    and getattr(handle, "checkout_pin_deferred_fallback", False)
                                ):
                                    return VerifyResult(ok=False, reason_code="isolated_verify_unavailable")
                            try:
                                _fingerprint_scoped_worktree(
                                    str(handle.worktree_dir), scope.changed_paths, linked_mounts=handle.linked_mounts,
                                    blob_hashes_out=blobs, snapshot_hashes_out=snapshots, modes_out=modes,
                                    from_git_candidates=True, eff_base=base,
                                )
                            except StoreError:
                                return VerifyResult(ok=False, reason_code="isolated_verify_unavailable")
                            if rmode_v != REMOTE_VERIFY_MODE_HOST:
                                v_kwargs.update(expected_git_base=base, expected_snapshot_files=snapshots)
                            verified_commit.update(expected_blob_hashes=blobs, expected_modes=modes)
                    nonlocal pre_verify_changed
                    pre_set_snapshot: set[str] | None = None

                    def _snapshot_changed_paths() -> set[str]:
                        collect_fn = getattr(self.runtime, "_collect_worktree_changes", None)
                        if not callable(collect_fn):
                            return set()
                        snap = set(collect_fn(handle))
                        eff_base = handle.effective_base or handle.base_commit
                        if eff_base:
                            from .runtime import _collect_committed_diff_paths, _run_git

                            head_proc = _run_git(
                                handle.worktree_dir, "rev-parse", "HEAD", check=False, timeout=5.0,
                            )
                            cur_head = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
                            if cur_head and cur_head != eff_base:
                                committed_paths, _ = _collect_committed_diff_paths(
                                    handle.worktree_dir, eff_base, cur_head,
                                )
                                snap.update(committed_paths)
                        return snap

                    try:
                        if callable(getattr(self.runtime, "_collect_worktree_changes", None)):
                            from .runtime import update_stage_tracking_pre_verify

                            pre_set_snapshot = _snapshot_changed_paths()
                            pre_verify_changed = update_stage_tracking_pre_verify(
                                handle.worktree_dir,
                                pre_set_snapshot,
                                first_seen_stage,
                                post_verify_fingerprints,
                            )
                    except Exception:
                        pre_verify_changed = None
                        pre_set_snapshot = None
                    try:
                        return self.runtime.run_verification(
                            handle,
                            job["verifyCommands"],
                            job["verifyPythonPath"],
                            **v_kwargs,
                        )
                    except JobLaunchUnstarted as exc:
                        if need_isolated:
                            from .runtime import VerifyResult

                            return VerifyResult(
                                ok=False,
                                passed_count=0,
                                total_count=len(job.get("verifyCommands") or []),
                                reason_code="isolated_verify_unavailable",
                                failure={
                                    "checkName": "isolated-docker-launch" if is_docker_verify_strict() else "verify-launch",
                                    "exitCode": -1,
                                    "outputPreview": redact_secrets_only(
                                        f"{'isolated docker' if is_docker_verify_strict() else 'verify'} launch unstarted: {exc}"
                                    )[:1200],
                                },
                            )
                        raise
                    finally:
                        if pre_set_snapshot is not None:
                            try:
                                from .runtime import update_stage_tracking_post_verify

                                post_set_snapshot = _snapshot_changed_paths()
                                update_stage_tracking_post_verify(
                                    handle.worktree_dir,
                                    pre_set_snapshot,
                                    post_set_snapshot,
                                    first_seen_stage,
                                    post_verify_fingerprints,
                                )
                            except Exception:
                                pass

                runner_kwargs: dict[str, Any] = {
                    "workspace": handle.worktree_dir,
                    "prompt": prompt,
                    "timeout_seconds": job["timeoutSeconds"],
                    "model": model,
                    "effort": effort,
                    "resume_session_id": session_id,
                    "on_progress": _on_live_progress,
                    "cancel_check": lambda: self._is_cancelled(dispatch_id, cancel_ev),
                }
                if self._worker_runner_accepts_proc_meta:
                    runner_kwargs["on_proc_meta"] = _record_proc_meta
                    if self._worker_runner_requires_on_pid:
                        # Satisfy required legacy on_pid kwarg without double-writing when on_proc_meta is active
                        runner_kwargs["on_pid"] = lambda _pid: None
                else:
                    runner_kwargs["on_pid"] = lambda pid: self.store.mark_dispatch_runtime(dispatch_id, pid=pid)
                if self._worker_runner_accepts_adapter and adapter_snap is not None:
                    runner_kwargs["adapter"] = adapter_snap
                if self._worker_runner_accepts_prompt_sections:
                    runner_kwargs["prompt_sections"] = code_sections
                if self._worker_runner_accepts_read_only:
                    runner_kwargs["read_only"] = False
                outcome = self._normalize_headless_auth_outcome(
                    self._worker_runner(cli, **runner_kwargs)
                )
                last_outcome = outcome
                if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                    stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                    if stop_reason == "task_cancelled":
                        self._clear_handoff(*handoff_key)
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code=stop_reason,
                        stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                    )
                    return
                if outcome.reason_code not in ("headless_launch_failed", "prompt_budget_exceeded") and not self._is_cancelled(dispatch_id, cancel_ev):
                    out_tx_c = getattr(outcome, "transmitted_prompt", None)
                    out_tx_ids_c = getattr(outcome, "transmitted_mention_ids", None)
                    _confirm_mentions_once_code(
                        out_tx_c if isinstance(out_tx_c, str) and out_tx_c != "" else None,
                        out_tx_ids_c if isinstance(out_tx_ids_c, list) else None,
                    )
                any_early_stopped = any_early_stopped or bool(getattr(outcome, "early_stopped", False))
                if outcome.session_id:
                    session_id = outcome.session_id

                # Persist honest per-call usage records (1-based turn & namespaced call_id prevent Turn 0/1 collisions!)
                try:
                    turn_no = turn + 1
                    actual_fwd_c = getattr(outcome, "forward_bytes", None)
                    if outcome.reason_code == "headless_launch_failed":
                        actual_fwd_c = 0
                    elif actual_fwd_c is None:
                        actual_fwd_c = len(prompt.encode("utf-8"))
                    u_recs = list(getattr(outcome, "usage_records", None) or [])
                    if not u_recs:
                        self.store.record_usage_call(
                            project_id=job["projectId"],
                            task_ref=job["taskRef"],
                            dispatch_id=dispatch_id,
                            attempt=int(job.get("attempt") or 1),
                            turn=turn_no,
                            call_id=f"t{turn_no}:call-1",
                            role=role,
                            model=outcome.actual_model or str(model or ""),
                            purpose="rework" if turn > 0 else "implement",
                            granularity="call",
                            source="unknown",
                            precision="unknown",
                            forward_bytes=actual_fwd_c,
                            unknown_reason="usage_not_reported_by_runner",
                        )
                    else:
                        for ur in u_recs:
                            raw_cid = str(getattr(ur, "call_id", "call-1") or "call-1")
                            inner_turn = max(1, int(getattr(ur, "turn", 1) or 1))
                            ur_fwd = 0 if outcome.reason_code == "headless_launch_failed" else getattr(ur, "forward_bytes", None)
                            self.store.record_usage_call(
                                project_id=job["projectId"],
                                task_ref=job["taskRef"],
                                dispatch_id=dispatch_id,
                                attempt=int(job.get("attempt") or 1),
                                turn=turn_no,
                                call_id=f"r{turn_no}:t{inner_turn}:{raw_cid}",
                                role=role,
                                model=str(getattr(ur, "model", "") or outcome.actual_model or str(model or "")),
                                purpose="rework" if turn > 0 else str(getattr(ur, "purpose", "implement") or "implement"),
                                input_tokens=getattr(ur, "input_tokens", None),
                                cache_read_tokens=getattr(ur, "cache_read_tokens", None),
                                cache_write_tokens=getattr(ur, "cache_write_tokens", None),
                                output_tokens=getattr(ur, "output_tokens", None),
                                input_includes_cache=getattr(ur, "input_includes_cache", None),
                                is_cumulative=bool(getattr(ur, "is_cumulative", False)),
                                granularity=str(getattr(ur, "granularity", "call") or "call"),
                                source=str(getattr(ur, "source", "unknown") or "unknown"),
                                precision=str(getattr(ur, "precision", "unknown") or "unknown"),
                                cost_amount=getattr(ur, "cost_amount", None),
                                cost_currency=str(getattr(ur, "cost_currency", "") or ""),
                                forward_bytes=ur_fwd,
                                unknown_reason=str(getattr(ur, "unknown_reason", "") or ""),
                            )
                except Exception:
                    pass

                if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                    stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                    if stop_reason == "task_cancelled":
                        self._clear_handoff(*handoff_key)
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code=stop_reason,
                        stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                    )
                    return
                is_fast_crash = self._record_role_outcome(
                    role,
                    outcome,
                    project_id=job["projectId"],
                    task_ref=job["taskRef"],
                    turn=turn,
                    has_custom_override=bool(job.get("modelOverride") or job.get("effortOverride")),
                    dispatch_id=dispatch_id,
                    cancel_ev=cancel_ev,
                )

                if not outcome.completed:
                    out_rc = outcome.reason_code or "headless_cli_failed"
                    stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev)
                    if stop_reason:
                        out_rc = stop_reason
                    elif out_rc == "task_cancelled":
                        out_rc = "task_cancelled"
                    if (
                        out_rc == "headless_no_project_changes"
                        and self._is_readonly_review_summary(
                            str(getattr(outcome, "summary", "") or ""),
                            outcome=outcome,
                        )
                    ):
                        self._finish_readonly_misdispatch(
                            dispatch_id,
                            job,
                            outcome,
                            session_id=session_id,
                            stats=self._build_stats(
                                outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info,
                            ),
                        )
                        return
                    is_recoverable_exit = (
                        out_rc in ("headless_timed_out", "headless_stalled", "headless_cli_failed")
                        or out_rc.startswith("headless_cli_exit_")
                    )
                    is_timeout_or_stall = out_rc in ("headless_timed_out", "headless_stalled")
                    has_changes = (
                        self.runtime.has_worktree_changes(handle)
                        if (is_recoverable_exit or out_rc == "headless_runner_interrupted")
                        else False
                    )
                    # P0-2 Salvage Verify: if CLI exited non-zero, timed out, or stalled AFTER writing real code,
                    # verify it against objective verifyCommands. Timeout/stall keep the parsed_completed fallback;
                    # non-zero CLI exits MUST have verifyCommands so unchecked code is never marked green.
                    can_salvage = (
                        is_recoverable_exit
                        and not self._is_cancelled(dispatch_id, cancel_ev)
                        and has_changes
                        and (
                            bool(job["verifyCommands"])
                            or (is_timeout_or_stall and bool(getattr(outcome, "parsed_completed", False)))
                        )
                    )
                    if can_salvage:
                        if hasattr(self.runtime, "detach_repo_map"):
                            detached_ok = self.runtime.detach_repo_map(handle)
                            if not detached_ok:
                                time.sleep(0.05)
                                detached_ok = self.runtime.detach_repo_map(handle)
                            if not detached_ok:
                                self._finish_dispatch(
                                    dispatch_id,
                                    passed=False,
                                    reason_code="worktree_prepare_failed",
                                    exit_code=outcome.exit_code,
                                    session_id=session_id,
                                    actual_model=outcome.actual_model,
                                    summary="无法在验收前清理临时 .teamup/repo-map.md",
                                    stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                                )
                                return
                        self.store.mark_dispatch_runtime(dispatch_id, status="verifying")
                        self._update_live_progress_fenced(
                            dispatch_id,
                            cancel_ev,
                            {
                                "turn": turn,
                                "phase": "verifying",
                                "currentAction": "运行兜底门禁验收",
                                "elapsedSec": round(float(outcome.elapsed_sec or 0.0), 1),
                                "diffStats": live_state["diff"],
                                "changedFiles": live_state["diff"]["files"],
                                "insertions": live_state["diff"]["insertions"],
                                "deletions": live_state["diff"]["deletions"],
                            },
                            notify=True,
                        )
                        salvage_verify = _run_verify_tracked()
                        last_verify = salvage_verify
                        if (
                            salvage_verify.reason_code == "orphan_process_drain_unverified"
                            or self.store.is_dispatch_drain_held(dispatch_id)
                        ):
                            keep_worktree_mounts_detached = True
                            self._finish_dispatch(
                                dispatch_id,
                                passed=False,
                                reason_code="orphan_process_drain_unverified",
                                exit_code=outcome.exit_code,
                                session_id=session_id,
                                actual_model=outcome.actual_model,
                                summary=self._best_summary(outcome),
                                verify_failure=salvage_verify.failure,
                                stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                                proc_meta=getattr(salvage_verify, "pending_proc_meta", None),
                            )
                            return
                        if salvage_verify.ok:
                            salvaged = True
                            salvage_origin_rc = out_rc
                            salvage_origin_exit = outcome.exit_code
                            break
                        # A definitive rejection of the isolated candidate takes
                        # precedence over the initial worker exit that led to salvage.
                        fail_code = (
                            salvage_verify.reason_code
                            if salvage_verify.reason_code in (
                                "task_cancelled",
                                "verify_hook_config_invalid",
                                "isolated_verify_unavailable",
                                "orphan_process_drain_unverified",
                            ) or (bind_isolated and salvage_verify.reason_code in (
                                "mcp_verify_content_drift", "headless_write_scope_mismatch",
                            ))
                            else (out_rc or "headless_timed_out")
                        )
                        if fail_code == "task_cancelled":
                            fail_code = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                        if fail_code == "task_cancelled":
                            self._clear_handoff(*handoff_key)
                        else:
                            self._capture_handoff(
                                job, handle, reason_code=fail_code, verify_failure=salvage_verify.failure,
                            )
                        failed_stats = self._build_stats(
                            outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info,
                        )
                        if bind_isolated and fail_code != out_rc:
                            failed_stats.update(salvageReasonCode=out_rc, salvageExitCode=outcome.exit_code)
                        self._finish_dispatch(
                            dispatch_id,
                            passed=False,
                            reason_code=fail_code,
                            exit_code=outcome.exit_code,
                            session_id=session_id,
                            actual_model=outcome.actual_model,
                            summary=self._best_summary(outcome),
                            verify_failure=salvage_verify.failure,
                            stats=failed_stats,
                        )
                        return

                    should_handoff = (
                        (
                            (is_recoverable_exit or out_rc == "headless_runner_interrupted")
                            and has_changes
                        )
                        or (turn > 0 and last_verify and not last_verify.ok)
                    )
                    if should_handoff:
                        if self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) == "task_cancelled":
                            self._clear_handoff(*handoff_key)
                        else:
                            self._capture_handoff(
                                job,
                                handle,
                                reason_code=out_rc,
                                verify_failure=(last_verify.failure if turn > 0 and last_verify else None),
                            )
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code=out_rc,
                        exit_code=outcome.exit_code,
                        session_id=session_id,
                        actual_model=outcome.actual_model,
                        summary=self._best_summary(outcome),
                        verify_failure=(last_verify.failure if turn > 0 and last_verify else None),
                        stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                        is_infra_crash=is_fast_crash,
                    )
                    return

                # Remove Team Up's injected `.teamup/repo-map.md` BEFORE verification so git-cleanliness tests never see it
                if hasattr(self.runtime, "detach_repo_map"):
                    detached_ok = self.runtime.detach_repo_map(handle)
                    if not detached_ok:
                        time.sleep(0.05)
                        detached_ok = self.runtime.detach_repo_map(handle)
                    if not detached_ok:
                        self._finish_dispatch(
                            dispatch_id,
                            passed=False,
                            reason_code="worktree_prepare_failed",
                            exit_code=outcome.exit_code,
                            session_id=session_id,
                            actual_model=outcome.actual_model,
                            summary="无法在验收前清理临时 .teamup/repo-map.md",
                            stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                        )
                        return
                # Run native verification commands BEFORE committing
                self.store.mark_dispatch_runtime(dispatch_id, status="verifying")
                self._update_live_progress_fenced(
                    dispatch_id,
                    cancel_ev,
                    {
                        "turn": turn,
                        "phase": "verifying",
                        "currentAction": "运行门禁验收命令",
                        "elapsedSec": round(float(outcome.elapsed_sec or 0.0), 1),
                        "diffStats": live_state["diff"],
                        "changedFiles": live_state["diff"]["files"],
                        "insertions": live_state["diff"]["insertions"],
                        "deletions": live_state["diff"]["deletions"],
                    },
                    notify=True,
                )
                verify_res = _run_verify_tracked()
                last_verify = verify_res
                if (
                    verify_res.reason_code == "orphan_process_drain_unverified"
                    or self.store.is_dispatch_drain_held(dispatch_id)
                ):
                    keep_worktree_mounts_detached = True
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code="orphan_process_drain_unverified",
                        exit_code=outcome.exit_code,
                        session_id=session_id,
                        actual_model=outcome.actual_model,
                        summary=self._best_summary(outcome),
                        verify_failure=verify_res.failure,
                        stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                        proc_meta=getattr(verify_res, "pending_proc_meta", None),
                    )
                    return
                if verify_res.ok:
                    break
                if (
                    turn == 0
                    and bool(session_id)
                    and verify_res.reason_code == "verify_hook_failed"
                    and not self._is_cancelled(dispatch_id, cancel_ev)
                ):
                    # Stage 1: Give the same warm worker 1 fast in-session fix turn with exact traceback
                    fail = verify_res.failure or {}
                    rework_feedback = (
                        f"验收命令 {fail.get('checkName', 'verify')} 退出码 {fail.get('exitCode')}:\n"
                        f"{fail.get('outputPreview', '')}\n请直接定位根因并修复，不要修改批准路径外的文件。"
                    )
                    self.store.mark_dispatch_runtime(dispatch_id, status="running")
                    if hasattr(self.runtime, "ensure_repo_map_file"):
                        try:
                            repo_map_file = self.runtime.ensure_repo_map_file(handle, job["paths"])
                        except Exception:
                            repo_map_file = None
                    self._update_live_progress_fenced(
                        dispatch_id,
                        cancel_ev,
                        {
                            "turn": turn + 1,
                            "phase": "thinking",
                            "currentAction": "原端热会话自修验收问题",
                            "elapsedSec": round(float(outcome.elapsed_sec or 0.0), 1),
                            "diffStats": live_state["diff"],
                            "changedFiles": live_state["diff"]["files"],
                            "insertions": live_state["diff"]["insertions"],
                            "deletions": live_state["diff"]["deletions"],
                        },
                        notify=True,
                    )
                    continue

                if (
                    turn == 1
                    and bool(session_id)
                    and not advisor_used
                    and verify_res.reason_code == "verify_hook_failed"
                    and not self._is_cancelled(dispatch_id, cancel_ev)
                ):
                    # Stage 2: Cross-role read-only technical advisor consult (max 1 per attempt)
                    if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                        stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                        if stop_reason == "task_cancelled":
                            self._clear_handoff(*handoff_key)
                        self._finish_dispatch(
                            dispatch_id,
                            passed=False,
                            reason_code=stop_reason,
                            stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                        )
                        return
                    advisor_used = True
                    clis_now = self.clis()
                    advisor_role = select_advisor_role(
                        clis_now,
                        failing_role=role,
                        quota_score_fn=self.quota_bridge.role_quota_score,
                        contract_verifier=self._advisor_contract_verifier,
                    )
                    if advisor_role and clis_now.get(advisor_role):
                        if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                            stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                            if stop_reason == "task_cancelled":
                                self._clear_handoff(*handoff_key)
                            self._finish_dispatch(
                                dispatch_id,
                                passed=False,
                                reason_code=stop_reason,
                                stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                            )
                            return
                        self._update_live_progress_fenced(
                            dispatch_id,
                            cancel_ev,
                            {
                                "turn": turn,
                                "phase": "advising",
                                "currentAction": f"只读顾问会诊中 ({advisor_role})",
                                "advisorRole": advisor_role,
                                "elapsedSec": round(float(outcome.elapsed_sec or 0.0), 1),
                                "diffStats": live_state["diff"],
                                "changedFiles": live_state["diff"]["files"],
                                "insertions": live_state["diff"]["insertions"],
                                "deletions": live_state["diff"]["deletions"],
                            },
                            notify=True,
                        )
                        try:
                            adv_kwargs: dict[str, Any] = {
                                "job": job,
                                "handle": handle,
                                "verify_failure": verify_res.failure,
                                "timeout_seconds": self._advisor_timeout_sec,
                                "cancel_check": lambda: self._is_cancelled(dispatch_id, cancel_ev),
                            }
                            if self._advisor_runner is run_advisor_consult:
                                adv_kwargs["repo_map_text"] = repo_map_text
                                adv_kwargs["contract_verifier"] = self._advisor_contract_verifier
                            adv_out = self._advisor_runner(clis_now[advisor_role], **adv_kwargs)
                        except Exception as adv_exc:
                            adv_out = AdvisorOutcome(
                                ok=False,
                                advisor_role=advisor_role,
                                verdict="fallback_escalate",
                                reason_code="advisor_error",
                                raw_summary=redact_secrets_only(str(adv_exc))[:200],
                            )
                        # Check cancellation/shutdown BEFORE emitting telemetry/events so cancelled runs never pollute failure metrics
                        stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev)
                        if stop_reason or adv_out.reason_code == "task_cancelled":
                            final_stop_rc = stop_reason or "task_cancelled"
                            if final_stop_rc == "task_cancelled":
                                self._clear_handoff(*handoff_key)
                            self._finish_dispatch(
                                dispatch_id,
                                passed=False,
                                reason_code=final_stop_rc,
                                stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                            )
                            return
                        advisor_info = {
                            "role": advisor_role,
                            "verdict": adv_out.verdict,
                            "reasonCode": adv_out.reason_code,
                            "durationSec": adv_out.duration_sec,
                            "rootCause": adv_out.root_cause[:240],
                            "rescued": False,
                        }
                        try:
                            record_telemetry_event(
                                self.store.db_path,
                                {
                                    "category": "advisor",
                                    "event_name": "advisor_consult",
                                    "outcome": "ok" if (adv_out.ok and adv_out.verdict == "patch_plan") else ("blocked" if adv_out.verdict == "escalate_execution" else "failed"),
                                    "role": advisor_role,
                                    "mode": "cli",
                                    "project_id": job["projectId"],
                                    "task_id": job["taskRef"],
                                    "meta": {
                                        "cardId": job["cardId"],
                                        "dispatchId": dispatch_id,
                                        "verdict": adv_out.verdict,
                                        "reasonCode": adv_out.reason_code,
                                        "durationMs": int(round(adv_out.duration_sec * 1000)),
                                        "recommendedRole": role,
                                    },
                                },
                            )
                        except Exception:
                            pass
                        try:
                            verdict_zh = (
                                "已给出精确修补方案，原端热会话微修中"
                                if adv_out.verdict == "patch_plan"
                                else ("建议直接换端执行" if adv_out.verdict == "escalate_execution" else f"会诊降级 ({adv_out.reason_code})")
                            )
                            self.store.emit_event(
                                kind="advisor_consult",
                                project_id=job["projectId"],
                                task_ref=job["taskRef"],
                                sender_role=advisor_role,
                                text=f"只读顾问 {advisor_role} 会诊 {job['cardId']}：{verdict_zh}",
                                meta={
                                    "cardId": job["cardId"],
                                    "dispatchId": dispatch_id,
                                    "advisorRole": advisor_role,
                                    "workerRole": role,
                                    "verdict": adv_out.verdict,
                                    "reasonCode": adv_out.reason_code,
                                },
                            )
                        except Exception:
                            pass
                        if adv_out.ok and adv_out.verdict == "patch_plan" and adv_out.plan_text:
                            fail = verify_res.failure or {}
                            rework_feedback = (
                                f"验收命令 {fail.get('checkName', 'verify')} 退出码 {fail.get('exitCode')}:\n"
                                f"{fail.get('outputPreview', '')[:1200]}\n\n"
                                f"{adv_out.plan_text}\n"
                                "请严格按上述技术方案在批准路径内做最小修改并重跑验收。"
                            )
                            self.store.mark_dispatch_runtime(dispatch_id, status="running")
                            if hasattr(self.runtime, "ensure_repo_map_file"):
                                try:
                                    repo_map_file = self.runtime.ensure_repo_map_file(handle, job["paths"])
                                except Exception:
                                    repo_map_file = None
                            self._update_live_progress_fenced(
                                dispatch_id,
                                cancel_ev,
                                {
                                    "turn": turn + 1,
                                    "phase": "thinking",
                                    "currentAction": f"按顾问方案微修中 ({advisor_role})",
                                    "elapsedSec": round(float(outcome.elapsed_sec or 0.0), 1),
                                    "diffStats": live_state["diff"],
                                    "changedFiles": live_state["diff"]["files"],
                                    "insertions": live_state["diff"]["insertions"],
                                    "deletions": live_state["diff"]["deletions"],
                                },
                                notify=True,
                            )
                            continue

                stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev)
                if stop_reason:
                    if stop_reason == "task_cancelled":
                        self._clear_handoff(*handoff_key)
                    self._finish_dispatch(
                        dispatch_id,
                        passed=False,
                        reason_code=stop_reason,
                        stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                    )
                    return
                verify_rc = verify_res.reason_code or "verify_hook_failed"
                if verify_rc == "task_cancelled":
                    verify_rc = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                if verify_rc == "task_cancelled":
                    self._clear_handoff(*handoff_key)
                elif verify_rc != "verify_hook_config_invalid":
                    self._capture_handoff(
                        job,
                        handle,
                        reason_code=verify_rc,
                        verify_failure=verify_res.failure,
                    )
                self._finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code=verify_rc,
                    exit_code=outcome.exit_code,
                    session_id=session_id,
                    actual_model=outcome.actual_model,
                    summary=self._best_summary(outcome),
                    verify_failure=verify_res.failure,
                    stats=self._build_stats(outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                )
                return

            stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev)
            if stop_reason:
                if stop_reason == "task_cancelled":
                    self._clear_handoff(*handoff_key)
                self._finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code=stop_reason,
                    stats=self._build_stats(last_outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                )
                return

            # Strict exclusive_paths diff gate + clean commit
            commit_msg = f"teamup({job['taskRef']}/{job['cardId']}): {job['cardTitle'][:80]}"
            if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                if stop_reason == "task_cancelled":
                    self._clear_handoff(*handoff_key)
                self._finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code=stop_reason,
                    stats=self._build_stats(last_outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                )
                return
            if bind_isolated and (not verified_commit or not last_verify or not last_verify.ok):
                self._finish_dispatch(dispatch_id, passed=False, reason_code="isolated_verify_unavailable")
                return
            cleanup_oos_fn = getattr(self.runtime, "cleanup_benign_out_of_scope", None)
            if callable(cleanup_oos_fn):
                try:
                    cleanup_oos_fn(handle, job["paths"], pre_verify_changed=pre_verify_changed)
                except Exception:
                    pass
            commit_kwargs: dict[str, Any] = dict(verified_commit)
            if pre_verify_changed is not None:
                try:
                    c_sig = inspect.signature(self.runtime.commit_scoped_changes)
                    if "pre_verify_changed" in c_sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in c_sig.parameters.values()
                    ):
                        commit_kwargs["pre_verify_changed"] = pre_verify_changed
                except (TypeError, ValueError):
                    pass
            diff_res = self.runtime.commit_scoped_changes(handle, job["paths"], commit_msg, **commit_kwargs)
            keep_worktree_mounts_detached = True
            if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                if stop_reason == "task_cancelled":
                    self._clear_handoff(*handoff_key)
                self._finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code=stop_reason,
                    stats=self._build_stats(last_outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                )
                return
            if not diff_res.ok:
                if (
                    diff_res.reason_code == "headless_no_project_changes"
                    and self._is_readonly_review_summary(
                        str(getattr(last_outcome, "summary", "") or "") if last_outcome is not None else "",
                        outcome=last_outcome,
                    )
                ):
                    self._finish_readonly_misdispatch(
                        dispatch_id,
                        job,
                        last_outcome,
                        session_id=session_id,
                        stats=self._build_stats(
                            last_outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info,
                        ),
                    )
                    return
                summary_msg = (
                    format_scope_mismatch_summary(
                        diff_res.out_of_scope_paths,
                        getattr(diff_res, "out_of_scope_details", None),
                    )
                    if diff_res.out_of_scope_paths
                    else self._best_summary(last_outcome)
                )
                if diff_res.reason_code == "headless_write_scope_mismatch" and diff_res.out_of_scope_paths:
                    self._capture_handoff(
                        job,
                        handle,
                        reason_code=diff_res.reason_code,
                        verify_failure={
                            "checkName": "write_scope",
                            "exitCode": 1,
                            "outputPreview": summary_msg,
                        },
                    )
                self._finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code=diff_res.reason_code,
                    exit_code=last_outcome.exit_code if last_outcome else None,
                    session_id=session_id,
                    actual_model=last_outcome.actual_model if last_outcome else "",
                    summary=summary_msg,
                    stats=self._build_stats(last_outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                )
                return

            stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev)
            if stop_reason:
                if stop_reason == "task_cancelled":
                    self._clear_handoff(*handoff_key)
                self._finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code=stop_reason,
                    stats=self._build_stats(last_outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                )
                return

            if advisor_info is not None:
                advisor_info["rescued"] = True
            final_summary = self._best_summary(last_outcome)
            if salvaged:
                if salvage_origin_rc in ("headless_timed_out", "headless_stalled"):
                    if final_summary.startswith("已运行 ") and ("超时上限" in final_summary or "静默无活动" in final_summary):
                        final_summary = "已完成改动并通过兜底验收"
                    final_summary = f"[超时/静默兜底验收通过] {final_summary}".strip()[:600]
                else:
                    final_summary = f"[非零退出兜底验收通过] {final_summary}".strip()[:600]
            delivery_exit_code = 0
            if salvaged and salvage_origin_exit is not None:
                delivery_exit_code = salvage_origin_exit
            final_stats = self._build_stats(last_outcome, salvaged=salvaged, early_stopped=any_early_stopped, advisor_consult=advisor_info)
            if salvaged:
                final_stats["salvageReasonCode"] = salvage_origin_rc
                final_stats["salvageExitCode"] = salvage_origin_exit
            if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                if stop_reason == "task_cancelled":
                    self._clear_handoff(*handoff_key)
                self._finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code=stop_reason,
                    stats=self._build_stats(last_outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                )
                return
            settled = self._finish_dispatch(
                dispatch_id,
                passed=True,
                exit_code=delivery_exit_code,
                commit_sha=diff_res.commit_sha,
                session_id=session_id,
                actual_model=last_outcome.actual_model if last_outcome else "",
                summary=final_summary,
                delivery={
                    "changedPaths": diff_res.changed_paths,
                    "changedFiles": diff_res.changed_paths,
                    "changedCount": len(diff_res.changed_paths),
                    "changedFileCount": len(diff_res.changed_paths),
                    "diffStats": diff_res.diff_stats,
                    "verifiedCount": last_verify.passed_count if last_verify else 0,
                    "verifyPassedCount": last_verify.passed_count if last_verify else 0,
                    **(
                        {"verifyMode": str(getattr(last_verify, "verify_mode", "") or "")}
                        if last_verify and getattr(last_verify, "verify_mode", "")
                        else {}
                    ),
                    "deliverySummary": final_summary,
                    "salvaged": salvaged,
                    **(
                        {
                            "salvageReasonCode": salvage_origin_rc,
                            "salvageExitCode": salvage_origin_exit,
                        }
                        if salvaged else {}
                    ),
                    **({"advisorConsult": advisor_info} if advisor_info else {}),
                },
                stats=final_stats,
            )
            self._clear_handoff(*handoff_key)
            if not self._is_cancelled(dispatch_id, cancel_ev):
                self._maybe_auto_accept_turbo(
                    settled,
                    dispatch_id=dispatch_id,
                    cancel_ev=cancel_ev,
                )
        except JobDrainUnverified as exc:
            # Process group drain could not be verified: freeze worktree mounts (do NOT detach while
            # surviving children may still read/write) and hold card non-retryable until verified drained.
            keep_worktree_mounts_detached = True
            pending_meta = getattr(exc, "pending_meta", None)
            if not isinstance(pending_meta, dict) or not pending_meta:
                pending_meta = (
                    {"procDrainUnverified": True, "drainHeld": True}
                    if bool(job.get("isolatedVerifyRequired"))
                    else None
                )
            self._finish_dispatch(
                dispatch_id,
                passed=False,
                reason_code="orphan_process_drain_unverified",
                summary=f"子进程组排空未确认，已冻结现场并阻断续派：{redact_secrets_only(str(exc))[:300]}",
                stats=self._build_stats(last_outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                proc_meta=pending_meta,
            )
        except Exception as exc:
            if self._is_dispatch_fenced(dispatch_id, cancel_ev):
                stop_reason = self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) or "task_cancelled"
                if stop_reason == "task_cancelled":
                    self._clear_handoff(job["runId"], job["cardId"])
                self._finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code=stop_reason,
                    stats=self._build_stats(last_outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                )
            else:
                self._finish_dispatch(
                    dispatch_id,
                    passed=False,
                    reason_code="headless_cli_failed",
                    summary=redact_secrets_only(str(exc))[:400],
                    stats=self._build_stats(last_outcome, early_stopped=any_early_stopped, advisor_consult=advisor_info),
                    _incident_scope="internal",
                    _incident_message=f"调度内部异常: {exc}",
                )
        finally:
            try:
                if self.store.is_dispatch_drain_held(dispatch_id):
                    keep_worktree_mounts_detached = True
            except Exception:
                keep_worktree_mounts_detached = True
            if handle is not None and not keep_worktree_mounts_detached:
                try:
                    self.runtime.detach_mounts(handle)
                except Exception:
                    pass
                try:
                    if self._cancel_or_interrupt_reason(dispatch_id, cancel_ev) == "task_cancelled":
                        self.store.prune_terminal_worktrees(self.runtime, job["taskRef"])
                        # Also remove this specific cancelled dispatch's worktree even while the run
                        # stays active (e.g. retry_card cancelled attempt 1 during prepare_worktree).
                        if handle.worktree_dir.exists():
                            self.runtime.cleanup_worktree(handle)
                except Exception:
                    pass
            with self._drain_cond:
                self._cancel_events.pop(dispatch_id, None)
                self._active_threads.pop(dispatch_id, None)
                self._pending_dispatches.discard(dispatch_id)
                self._active_dispatch_roles.pop(dispatch_id, None)
                self._drain_cond.notify_all()
            self.wake()
            self._sync_keep_awake_from_state()

    def _get_review_lock(self, task_ref: str) -> threading.Lock:
        with self._review_locks_guard:
            lk = self._review_locks.get(task_ref)
            if lk is None:
                lk = threading.Lock()
                self._review_locks[task_ref] = lk
            return lk

    def _is_run_terminal_or_inactive(self, task_ref: str) -> bool:
        try:
            with self.store._read() as conn:
                row = conn.execute(
                    "SELECT status, archived, deleted FROM runs WHERE task_ref = ?",
                    (task_ref,),
                ).fetchone()
            if row is None:
                return True
            return (
                bool(row["archived"])
                or bool(row["deleted"])
                or row["status"] in ("accepted", "cancelled")
            )
        except Exception:
            return False

    def run_review_for_task(
        self,
        ref: str,
        *,
        mode: str = "committee",
        triggered_by: str = "manual",
        timeout_seconds: int | None = None,
        author_roles: list[str] | None = None,
    ) -> dict[str, Any]:
        """Run serialized, handle-bound read-only review committee for a task and persist result."""
        if self.sandbox_mode:
            raise StoreError(
                "sandbox_read_only",
                "当前处于只读沙箱预览模式（TEAMUP_SANDBOX=1），已禁止写操作与启动真实 CLI",
                status=403,
            )
        initial = self.store.get_run_detail(ref)
        if not initial:
            raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
        if initial.get("archived"):
            raise StoreError("task_archived", "归档任务不支持发起新的审查", status=409)
        if initial.get("status") in ("accepted", "cancelled"):
            raise StoreError("run_already_terminal", "已验收或已取消的任务不支持发起新的审查", status=409)
        task_ref = str(initial["taskRef"])
        if not initial.get("diffFingerprint"):
            raise StoreError("review_no_committed_changes", "当前任务尚无已提交的代码改动可供审查", status=409)

        with self._lock:
            if triggered_by in ("manual", "cli") and self._draining:
                raise StoreError(
                    "daemon_draining",
                    "守护进程正在排空换版，暂不接受新的手动审查",
                    status=409,
                )
            with self._review_locks_guard:
                if task_ref in self._review_inflight:
                    raise StoreError("review_already_running", "该任务已有只读审查正在运行，请稍候", status=409)
                self._review_inflight.add(task_ref)
        self._sync_keep_awake_from_state()

        lk = self._get_review_lock(task_ref)
        try:
            with lk:
                detail = self.store.get_run_detail(task_ref)
                if not detail:
                    raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
                if detail.get("archived"):
                    raise StoreError("task_archived", "归档任务不支持发起新的审查", status=409)
                if detail.get("status") in ("accepted", "cancelled"):
                    raise StoreError("run_already_terminal", "已验收或已取消的任务不支持发起新的审查", status=409)
                expected_fp = str(detail.get("diffFingerprint") or "")
                if not expected_fp:
                    raise StoreError("review_no_committed_changes", "当前任务尚无已提交的代码改动可供审查", status=409)
                proj = self.store.get_project(detail["projectId"])
                if not proj:
                    raise StoreError("project_not_found", f"项目不存在: {detail['projectId']}", status=404)
                repo_path = Path(proj["workspace_path"])
                clis = self.clis()
                def _review_cancel_check() -> bool:
                    return self._stop.is_set() or self._is_run_terminal_or_inactive(task_ref)

                try:
                    review_kwargs: dict[str, Any] = {
                        "mode": mode,
                        "triggered_by": triggered_by,
                        "timeout_seconds": timeout_seconds,
                        "cancel_check": _review_cancel_check,
                        "contract_verifier": self._advisor_contract_verifier,
                    }
                    if author_roles is not None:
                        if not self._custom_review_runner:
                            review_kwargs["author_roles"] = author_roles
                        else:
                            try:
                                sig = inspect.signature(self._review_runner)
                                params = sig.parameters.values()
                                if "author_roles" in sig.parameters or any(
                                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params
                                ):
                                    review_kwargs["author_roles"] = author_roles
                            except (TypeError, ValueError):
                                pass
                    review_res = self._review_runner(
                        detail,
                        repo_path,
                        clis,
                        **review_kwargs,
                    )
                except ValueError as exc:
                    code = str(exc) or "review_failed"
                    if code == "review_no_verified_reviewer":
                        raise StoreError("review_no_verified_reviewer", "当前无就绪且通过签名核验的只读评审端（需 Codex 或 Antigravity）", status=503) from exc
                    if code == "review_no_committed_changes":
                        raise StoreError("review_no_committed_changes", "当前任务尚无已提交的代码改动可供审查", status=409) from exc
                    raise StoreError("review_failed", redact_secrets_only(code)[:240], status=500) from exc

                if self._is_run_terminal_or_inactive(task_ref):
                    raise StoreError(
                        "run_already_terminal",
                        "已验收或已取消的任务不可写入新的审查结果",
                        status=409,
                    )
                updated_detail = self.store.save_run_review_result(
                    task_ref,
                    review_res,
                    expected_fingerprint=expected_fp,
                )
                try:
                    record_telemetry_event(
                        self.store.db_path,
                        {
                            "category": "review",
                            "event_name": "review_committee",
                            "outcome": "blocked" if review_res.get("blocksRelease") else "ok",
                            "mode": str(review_res.get("mode") or mode),
                            "task_id": task_ref,
                            "meta": {
                                "verdict": str(review_res.get("verdict") or ""),
                                "blocksRelease": bool(review_res.get("blocksRelease")),
                                "triggeredBy": str(triggered_by),
                                "blockerCount": int(review_res.get("blockerCount") or 0),
                                "concernCount": int(review_res.get("concernCount") or 0),
                                "reviewerCount": len(review_res.get("reviewers") or []),
                            },
                        },
                    )
                except Exception:
                    pass
                return updated_detail.get("reviewResult") or review_res
        finally:
            should_wake = False
            with self._review_locks_guard:
                self._review_inflight.discard(task_ref)
                should_wake = task_ref in self._turbo_resume_refs
            with self._drain_cond:
                self._drain_cond.notify_all()
            if should_wake:
                self.wake()
            self._sync_keep_awake_from_state()

    _PLACEHOLDER_NON_CODE_SUMMARY = "已完成非代码任务交回"
    _CITATION_URL_RE = re.compile(
        r"(?<![A-Za-z0-9+.-])(?:"
        r"https?://(?:\[[0-9A-Fa-f:.]+\](?::[0-9]*)?[^\s<>\]\"'`]*|[^\s<>\]\"'`]+)"
        r"|file:///[^\s<>\]\"'`]+"
        r")"
    )
    _TRAILING_PUNCT_CHARS = ",;:!?）。，；：！？"
    _TRUNCATION_TAIL_RE = re.compile(r"^[.,;:!?)）。，；：！？]*(?:\.\.\.|…)")
    _TRUNCATION_END_RE = re.compile(r"[.,;:!?)）。，；：！？]*(?:\.\.\.|…)$")
    _TRAILING_DOT_SEG_RE = re.compile(r"[/\\]\.\.?$")
    _HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
    _WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:$")

    @classmethod
    def _strip_citation_trailing_punct(cls, raw_url: str) -> str:
        """Strip outer prose punctuation/unbalanced ')' while keeping balanced URL parens and checking file URLs before stripping '.' or ':'."""
        url = raw_url
        is_file = url.lower().startswith("file://")
        while url:
            ch = url[-1]
            if ch in cls._TRAILING_PUNCT_CHARS:
                if is_file and ch == ":" and not cls._is_valid_citation_url(url):
                    return ""
                url = url[:-1]
            elif ch == ")" and url.count(")") > url.count("("):
                url = url[:-1]
            elif ch == ".":
                if is_file:
                    if not cls._is_valid_citation_url(url):
                        return ""
                elif cls._TRAILING_DOT_SEG_RE.search(url):
                    break
                url = url[:-1]
            else:
                break
        return url

    @classmethod
    def _is_valid_citation_url(cls, raw_url: str) -> bool:
        """Validate URL syntax offline: real http(s) host+port or non-empty absolute file:/// path."""
        if (
            not isinstance(raw_url, str)
            or not raw_url
            or _TRUNCATION_MARKER in raw_url
            or "...[truncated" in raw_url
            or re.search(r"[\x00-\x1f\x7f\s]", raw_url)
            or cls._TRUNCATION_END_RE.search(raw_url)
        ):
            return False
        try:
            parsed = urlsplit(raw_url)
        except ValueError:
            return False
        scheme = parsed.scheme.lower()
        if scheme in ("http", "https"):
            try:
                _ = parsed.port
            except ValueError:
                return False
            host = (parsed.hostname or "").strip().lower().rstrip(".")
            if not host or ".." in host:
                return False
            if host == "localhost":
                return True
            try:
                ipaddress.ip_address(host)
                return True
            except ValueError:
                pass
            if re.fullmatch(r"[0-9.]+", host):
                return False
            if "." not in host:
                return False
            labels = host.split(".")
            if labels[-1].isdigit():
                return False
            return all(bool(cls._HOST_LABEL_RE.match(lbl)) for lbl in labels)
        if scheme == "file":
            if (parsed.netloc or "").lower() not in ("", "localhost"):
                return False
            raw_path = parsed.path or ""
            if not raw_path.startswith("/") or re.search(r"[\x00-\x1f\x7f\s]", raw_path):
                return False
            path_dec = unquote(raw_path)
            if not path_dec or re.search(r"[\x00-\x1f\x7f]", path_dec):
                return False
            raw_parts = re.split(r"[/\\]", path_dec)
            if any(p == ".." for p in raw_parts):
                return False
            parts = [p for p in raw_parts if p not in ("", ".")]
            if not parts:
                return False
            if len(parts) == 1 and cls._WIN_DRIVE_RE.match(parts[0]):
                return False
            return True
        return False

    @classmethod
    def _extract_expected_dispatches(cls, detail: dict[str, Any]) -> dict[str, tuple[int, str]] | None:
        """Extract exact per-card (attempt, dispatch_id) generation map for atomic auto-acceptance."""
        cards = detail.get("cards")
        if not isinstance(cards, list) or not cards:
            return None
        expected: dict[str, tuple[int, str]] = {}
        for card in cards:
            if not isinstance(card, dict) or card.get("status") != "passed":
                return None
            cid = str(card.get("cardId") or "").strip()
            try:
                attempt = int(card.get("attempt") or 0)
            except (TypeError, ValueError):
                return None
            if not cid or attempt <= 0:
                return None
            did = ""
            runs = card.get("runs") if isinstance(card.get("runs"), list) else []
            for run_item in reversed(runs):
                if (
                    isinstance(run_item, dict)
                    and run_item.get("status") == "passed"
                    and int(run_item.get("attempt") or 0) == attempt
                ):
                    did = str(run_item.get("dispatchId") or "").strip()
                    break
            if not did:
                did = str(card.get("latestDispatchId") or card.get("dispatchId") or "").strip()
            if not did:
                return None
            expected[cid] = (attempt, did)
        return expected

    @classmethod
    def _extract_readonly_turbo_evidence(cls, detail: dict[str, Any]) -> dict[str, Any] | None:
        """Build artifact-acceptance evidence for all-green non-salvaged consult/research turbo runs."""
        atype = str(detail.get("artifactType") or "code").strip().lower() or "code"
        if atype not in ("consult", "research"):
            return None
        bakeoff_obj = detail.get("bakeoff")
        if (
            str(detail.get("taskKind") or "").strip().lower() == "bakeoff"
            or (isinstance(bakeoff_obj, dict) and bakeoff_obj.get("enabled") is True)
        ):
            return None
        if detail.get("pendingDecisions"):
            return None
        cards = detail.get("cards")
        if not isinstance(cards, list) or not cards:
            return None
        multi = len(cards) > 1
        summaries: list[str] = []
        raw_citations: list[Any] = []
        for card in cards:
            if not isinstance(card, dict) or card.get("status") != "passed":
                return None
            delivery = card.get("delivery") if isinstance(card.get("delivery"), dict) else {}
            if delivery.get("salvaged") is True:
                return None
            runs = card.get("runs") if isinstance(card.get("runs"), list) else []
            for run_item in reversed(runs):
                if isinstance(run_item, dict) and run_item.get("status") == "passed":
                    stats_obj = run_item.get("stats")
                    if isinstance(stats_obj, dict) and stats_obj.get("salvaged") is True:
                        return None
                    break
            card_summary = str(delivery.get("deliverySummary") or "").strip()
            if not card_summary or card_summary == cls._PLACEHOLDER_NON_CODE_SUMMARY:
                return None
            if multi:
                summaries.append(f"[{card.get('cardId') or ''}] {card_summary}")
            else:
                summaries.append(card_summary)
            if isinstance(delivery.get("citations"), list):
                raw_citations.extend(delivery["citations"])
        conclusion = "\n\n".join(summaries).strip()
        if not conclusion:
            return None
        evidence: dict[str, Any] = {"conclusion": conclusion}
        if atype == "research":
            citations: list[dict[str, str]] = []
            seen_sources: set[str] = set()
            for item in raw_citations:
                src = ""
                excerpt = ""
                if isinstance(item, str):
                    src = item.strip()
                elif isinstance(item, dict):
                    src = str(
                        item.get("source") or item.get("url") or item.get("ref") or item.get("label") or ""
                    ).strip()
                    excerpt = str(item.get("excerpt") or item.get("note") or "").strip()
                if not src:
                    continue
                if src.lower().startswith(("http://", "https://", "file://")) and not cls._is_valid_citation_url(src):
                    continue
                if src not in seen_sources:
                    seen_sources.add(src)
                    citations.append({"source": src, **({"excerpt": excerpt} if excerpt else {})})
                    if len(citations) >= 20:
                        break
            if len(citations) < 20:
                trunc_spans = [
                    (tm.start(), tm.end())
                    for tm in re.finditer(re.escape(_TRUNCATION_MARKER), conclusion)
                ]
                for match in cls._CITATION_URL_RE.finditer(conclusion):
                    if any(not (te < match.start() or ts > match.end()) for ts, te in trunc_spans):
                        continue
                    raw_match = match.group(0)
                    tail_after = conclusion[match.end():]
                    if cls._TRUNCATION_END_RE.search(raw_match) or cls._TRUNCATION_TAIL_RE.match(tail_after):
                        continue
                    cleaned_url = cls._strip_citation_trailing_punct(raw_match)
                    if cleaned_url and cls._is_valid_citation_url(cleaned_url) and cleaned_url not in seen_sources:
                        seen_sources.add(cleaned_url)
                        citations.append({"source": cleaned_url})
                        if len(citations) >= 20:
                            break
            if not citations:
                return None
            evidence["citations"] = citations
        return evidence

    def _project_memory_context_block(
        self,
        project_id: str,
        target_paths: Any = (),
    ) -> str:
        """Best-effort bounded verified project-memory block for worker prompts."""
        pid = str(project_id or "").strip()
        if not pid:
            return ""
        try:
            raw_db_path = getattr(self.store, "db_path", None)
            if not raw_db_path:
                return ""
            mem_path = Path(raw_db_path).parent / "project-memory.sqlite3"
            if not mem_path.is_file():
                return ""
            paths = [str(p) for p in (target_paths or []) if str(p or "").strip()]
            block = VerifiedMemoryStore(mem_path).build_memory_context_block(
                pid,
                target_paths=paths,
            )
            return str(block or "")
        except Exception:
            return ""

    @staticmethod
    def _attach_optional_prompt_block(sections: Any, block: str) -> Any:
        if not block or sections is None:
            return sections
        try:
            existing = list(getattr(sections, "optional_blocks", ()) or ())
            if existing and str(existing[-1]).startswith("仓库结构速览"):
                existing.insert(len(existing) - 1, block)
            else:
                existing.append(block)
            return dc_replace(sections, optional_blocks=tuple(existing))
        except Exception:
            return sections

    def record_accepted_project_memory(
        self,
        task_ref: str,
        detail: dict[str, Any] | None = None,
        *,
        assume_accepted: bool = False,
    ) -> None:
        """Best-effort invalidate stale memories and persist memories from an accepted run."""
        try:
            run_detail: dict[str, Any] = dict(detail) if isinstance(detail, dict) else {}
            try:
                fetched = self.store.get_run_detail(task_ref)
                if isinstance(fetched, dict):
                    merged = dict(run_detail)
                    merged.update(fetched)
                    run_detail = merged
            except Exception:
                pass
            if not assume_accepted and str(run_detail.get("status") or "") != "accepted":
                return
            run_detail["status"] = "accepted"
            project_id = str(run_detail.get("projectId") or "").strip()
            if not project_id:
                return
            artifact_type = normalize_artifact_type(run_detail.get("artifactType") or "code")
            changed_paths: list[str] = []
            if artifact_type == "code":
                for source in (run_detail.get("changedPaths"),):
                    if isinstance(source, list):
                        changed_paths.extend(str(p) for p in source if p)
                cards = run_detail.get("cards")
                if isinstance(cards, list):
                    for card in cards:
                        if not isinstance(card, dict):
                            continue
                        delivery = card.get("delivery") if isinstance(card.get("delivery"), dict) else {}
                        ds = delivery.get("diffStats") if isinstance(delivery.get("diffStats"), dict) else {}
                        card_paths: list[str] = []
                        for source in (
                            delivery.get("changedPaths"),
                            delivery.get("changedFiles"),
                            ds.get("changedPaths"),
                            card.get("changedPaths"),
                        ):
                            if isinstance(source, list):
                                card_paths.extend(str(p) for p in source if p)
                        if not card_paths:
                            # Fallback to approved card scope ONLY when delivery has no real changed paths.
                            fallback = card.get("paths")
                            if isinstance(fallback, list):
                                card_paths.extend(str(p) for p in fallback if p)
                        changed_paths.extend(card_paths)
            mem_store = VerifiedMemoryStore(Path(self.store.db_path).parent / "project-memory.sqlite3")
            if artifact_type == "code" and changed_paths:
                mem_store.invalidate_stale_for_paths(project_id, changed_paths)
            for item in extract_memories_from_accepted_run(run_detail):
                if not isinstance(item, dict):
                    continue
                try:
                    mem_store.record_verified_memory(project_id, **item)
                except Exception:
                    continue
        except Exception:
            return

    def _try_turbo_auto_rework(
        self,
        task_ref: str,
        detail: dict[str, Any],
        review_res: dict[str, Any],
        gate_metrics: dict[str, Any],
        *,
        dispatch_fenced: Callable[[], bool] | None = None,
    ) -> bool:
        """Attempt at most one bounded review-triggered auto rework; never raise."""

        def _turbo_dispatch_fenced() -> bool:
            if callable(dispatch_fenced):
                try:
                    return bool(dispatch_fenced())
                except Exception:
                    return True
            return False

        try:
            stop_ev = getattr(self, "_stop", None)
            if stop_ev is not None and stop_ev.is_set():
                return False
            try:
                draining = bool(self.is_draining())
            except Exception:
                draining = bool(getattr(self, "_draining", False))
            if draining or _turbo_dispatch_fenced():
                return False
            if not task_ref or review_res.get("blocksRelease") is not True:
                return False
            raw_targets = review_res.get("reworkTargets")
            has_explicit_targets = isinstance(raw_targets, (list, tuple)) and bool(raw_targets)
            raw_findings = review_res.get("findings")
            has_fix_suggestion = isinstance(raw_findings, list) and any(
                isinstance(f, dict)
                and str(f.get("severity") or "").strip().lower() == "blocker"
                and bool(str(f.get("suggestion") or "").strip())
                for f in raw_findings
            )
            if not (has_explicit_targets or has_fix_suggestion):
                return False
            risk_assessment = gate_metrics.get("riskAssessment")
            if not isinstance(risk_assessment, dict):
                risk_assessment = {}
            with self._review_locks_guard:
                prior = int(self._auto_rework_rounds.get(task_ref, 0))
            policy = evaluate_auto_rework_policy(
                review_result=review_res,
                risk_assessment=risk_assessment,
                prior_auto_rework_rounds=prior,
                max_auto_rework_rounds=1,
            )
            if policy.get("shouldAutoRework") is not True:
                return False
            fresh_detail = self.store.get_run_detail(task_ref) or detail
            if not isinstance(fresh_detail, dict):
                fresh_detail = detail
            plan = build_rework_plan_from_review(fresh_detail, review_res)
            if not plan or not isinstance(plan, dict):
                return False
            if not callable(getattr(self.store, "rework_cards_from_review", None)):
                return False
            if _turbo_dispatch_fenced():
                return False
            with self._review_locks_guard:
                if int(self._auto_rework_rounds.get(task_ref, 0)) >= 1:
                    return False
                self._auto_rework_rounds[task_ref] = max(1, int(policy.get("nextRound") or 1))
            try:
                _updated, _pids, cancelled_ids, reworked = self.store.rework_cards_from_review(
                    task_ref,
                    feedback_by_card=plan,
                    expected_review_id=str(review_res.get("reviewId") or ""),
                    expected_review_fingerprint=str(review_res.get("diffFingerprint") or ""),
                    require_review_identity=bool(review_res.get("reviewId")),
                    drain_orphan=drain_orphaned_dispatch_process,
                )
            except Exception:
                with self._review_locks_guard:
                    # Roll back the consumed rework round so a failed store call never burns quota.
                    self._auto_rework_rounds.pop(task_ref, None)
                return False
            try:
                self.mark_cancelled(cancelled_ids)
            except Exception:
                pass
            ok_drained = False
            try:
                ok_drained, _ = self.store.drain_dispatches(
                    cancelled_ids,
                    drain_orphan=drain_orphaned_dispatch_process,
                )
            except Exception:
                ok_drained = False
            try:
                self.store.emit_event(
                    kind="review_rework",
                    project_id=detail.get("projectId") or "",
                    task_ref=task_ref,
                    text=f"评审阻断触发第 1 轮自动返工（{len(reworked)} 张卡），完成后将重新评审。",
                    meta={"autoReworkRound": 1, "reworkedCards": list(reworked or [])},
                    only_if_status="running",
                    require_active=False,
                )
            except Exception:
                pass
            if ok_drained:
                self.wake()
            return True
        except Exception:
            return False

    def _maybe_auto_accept_turbo(
        self,
        detail: dict[str, Any],
        *,
        dispatch_id: str = "",
        cancel_ev: threading.Event | None = None,
    ) -> None:
        """In `turbo` mode, auto-accept all-green non-salvaged consult/research runs or run Option-A committee gate before auto-merging code."""
        if (
            detail.get("approvalMode") != "turbo"
            or detail.get("status") != "ready_to_accept"
            or int(detail.get("failedCount") or 0) != 0
            or int(detail.get("passedCount") or 0) <= 0
            or int(detail.get("passedCount") or 0) != int(detail.get("totalCards") or 0)
        ):
            return

        def _turbo_dispatch_fenced() -> bool:
            if cancel_ev is not None and cancel_ev.is_set():
                return True
            candidate_ids: list[str] = []
            if dispatch_id:
                candidate_ids.append(str(dispatch_id))
            cards = detail.get("cards")
            if isinstance(cards, list):
                for card in cards:
                    if not isinstance(card, dict):
                        continue
                    card_did = str(card.get("latestDispatchId") or card.get("dispatchId") or "").strip()
                    if card_did and card_did not in candidate_ids:
                        candidate_ids.append(card_did)
            for did in candidate_ids:
                if did == dispatch_id:
                    if self._is_dispatch_fenced(did, cancel_ev):
                        return True
                elif self._is_dispatch_fenced(did, None):
                    return True
            return False

        if _turbo_dispatch_fenced():
            return
        task_ref = str(detail.get("taskRef") or "")
        atype = str(detail.get("artifactType") or "code").strip().lower() or "code"
        if atype in ("consult", "research"):
            def _emit_readonly_auto_accept_error(reason: str) -> None:
                if _turbo_dispatch_fenced():
                    return
                try:
                    self.store.emit_event(
                        kind="workbench_sync",
                        project_id=detail.get("projectId") or "",
                        task_ref=task_ref,
                        text=f"turbo 只读产物自动验收失败，保留在待验收状态: {reason}",
                        meta={"status": "ready_to_accept", "autoAcceptError": reason},
                        only_if_status="ready_to_accept",
                        require_active=True,
                    )
                except Exception:
                    pass

            evidence = self._extract_readonly_turbo_evidence(detail)
            if evidence is None:
                _emit_readonly_auto_accept_error("只读产物不满足 turbo 自动验收条件（返工、占位摘要、待决策或 bakeoff）")
                return
            expected_dispatches = self._extract_expected_dispatches(detail)
            if expected_dispatches is None:
                return
            if dispatch_id and str(dispatch_id) not in {did for _, did in expected_dispatches.values()}:
                return
            exec_roles = {
                str(c.get("assignedRole") or "").strip().lower()
                for c in (detail.get("cards") or [])
                if isinstance(c, dict) and c.get("assignedRole")
            }
            declared_caps: dict[str, bool] = {}
            reg = get_registry()
            for r_name in exec_roles:
                ad = reg.get(r_name)
                if ad is not None and ad.enabled:
                    for ck, cv in ad.capabilities.to_dict().items():
                        if cv is True:
                            declared_caps[ck] = True
            if _turbo_dispatch_fenced():
                return
            try:
                self.store.record_artifact_acceptance(
                    task_ref,
                    project_id=str(detail.get("projectId") or ""),
                    evidence=evidence,
                    declared_capabilities=declared_caps,
                    expected_dispatches=expected_dispatches,
                )
            except Exception as exc:
                reason = redact_secrets_only(str(exc))[:300] or exc.__class__.__name__
                _emit_readonly_auto_accept_error(reason)
            else:
                self.record_accepted_project_memory(task_ref, detail)
            return
        if atype != "code":
            return
        expected_fp = str(detail.get("diffFingerprint") or "")
        proj = self.store.get_project(detail.get("projectId") or "")
        repo_path = Path(proj["workspace_path"]) if proj and proj.get("workspace_path") else None
        need_auto_review, gate_metrics = should_auto_review_turbo(detail, repo_path=repo_path)
        author_roles: list[str] = []
        for c in (detail.get("cards") or []):
            if not isinstance(c, dict) or c.get("status") != "passed":
                continue
            role = str(c.get("authorRole") or c.get("assignedRole") or "").strip().lower()
            if role and role not in author_roles:
                author_roles.append(role)
        if need_auto_review:
            cur_rev = detail.get("reviewResult") if isinstance(detail.get("reviewResult"), dict) else None
            has_fresh_review = bool(cur_rev and not cur_rev.get("stale") and cur_rev.get("diffFingerprint") == expected_fp)
            if has_fresh_review:
                if cur_rev.get("blocksRelease") is True:
                    self._try_turbo_auto_rework(
                        task_ref, detail, cur_rev, gate_metrics,
                        dispatch_fenced=_turbo_dispatch_fenced,
                    )
                    return
            else:
                clis = self.clis()
                # Worker thread (not HTTP): always allow live contract probe so cold cache / Store upgrade cannot bypass the gate!
                probe_verifier = self._advisor_contract_verifier or (lambda c: verify_advisor_cli_contract(c, allow_probe=True))
                has_reviewer = self._custom_review_runner or bool(
                    select_review_roles(
                        clis, mode="committee", contract_verifier=probe_verifier,
                        author_roles=author_roles or None,
                    )
                )
                if has_reviewer:
                    try:
                        rev_res = self.run_review_for_task(
                            task_ref, mode="committee", triggered_by="turbo_auto_gate",
                            author_roles=author_roles or None,
                        )
                        if rev_res.get("blocksRelease") is True:
                            self._try_turbo_auto_rework(
                                task_ref, detail, rev_res, gate_metrics,
                                dispatch_fenced=_turbo_dispatch_fenced,
                            )
                            return
                        expected_fp = str(rev_res.get("diffFingerprint") or expected_fp)
                    except StoreError as exc:
                        if exc.code == "review_already_running":
                            # Concurrent manual review is already in flight: register a continuation so the
                            # scheduler resumes the turbo gate as soon as the in-flight review settles!
                            if _turbo_dispatch_fenced():
                                return
                            with self._review_locks_guard:
                                self._turbo_resume_refs.add(task_ref)
                                still_inflight = task_ref in self._review_inflight
                            if not still_inflight:
                                if _turbo_dispatch_fenced():
                                    with self._review_locks_guard:
                                        self._turbo_resume_refs.discard(task_ref)
                                    return
                                self.wake()
                            self._sync_keep_awake_from_state()
                            return
                        if exc.code in ("run_already_terminal", "task_archived", "task_not_found"):
                            return
                        if _turbo_dispatch_fenced():
                            return
                        try:
                            self.store.emit_event(
                                kind="review_blocked",
                                project_id=detail.get("projectId") or "",
                                task_ref=task_ref,
                                text=f"turbo 合入前只读评审未能完成，已暂停自动合入: {redact_secrets_only(str(exc))[:240]}",
                                meta={"autoReviewError": redact_secrets_only(str(exc))[:300], "diffFingerprint": expected_fp, "gateMetrics": gate_metrics},
                                only_if_status="ready_to_accept",
                                require_active=True,
                                expected_fingerprint=expected_fp,
                            )
                        except Exception:
                            pass
                        return
                    except Exception as exc:
                        if _turbo_dispatch_fenced():
                            return
                        try:
                            self.store.emit_event(
                                kind="review_blocked",
                                project_id=detail.get("projectId") or "",
                                task_ref=task_ref,
                                text=f"turbo 合入前只读评审未能完成，已暂停自动合入: {redact_secrets_only(str(exc))[:240]}",
                                meta={"autoReviewError": redact_secrets_only(str(exc))[:300], "diffFingerprint": expected_fp, "gateMetrics": gate_metrics},
                                only_if_status="ready_to_accept",
                                require_active=True,
                                expected_fingerprint=expected_fp,
                            )
                        except Exception:
                            pass
                        return
                else:
                    # Option A gate requires review: NEVER auto-merge without a verified review,
                    # whether reviewers are in cooldown/unverified OR zero reviewer CLIs are configured.
                    any_configured = any(
                        bool(clis.get(r) and clis[r].configured and clis[r].exe)
                        for r in ADVISOR_PRIORITY_ORDER
                    )
                    err_code = "review_no_verified_reviewer" if any_configured else "review_no_configured_reviewer"
                    err_text = (
                        "只读评审端暂不可用（冷却或未通过签名核验），已暂停 turbo 自动合入，请人工复核。"
                        if any_configured
                        else "未配置可用的只读评审端（Codex 或 Antigravity），已暂停 turbo 自动合入，请人工复核或配置评审端。"
                    )
                    if _turbo_dispatch_fenced():
                        return
                    try:
                        self.store.emit_event(
                            kind="review_blocked",
                            project_id=detail.get("projectId") or "",
                            task_ref=task_ref,
                            text=err_text,
                            meta={"autoReviewError": err_code, "diffFingerprint": expected_fp, "gateMetrics": gate_metrics},
                            only_if_status="ready_to_accept",
                            require_active=True,
                            expected_fingerprint=expected_fp,
                        )
                    except Exception:
                        pass
                    return
        if _turbo_dispatch_fenced():
            return
        try:
            updated, _merge_res, newly_accepted = self.store.accept_run_safely(
                task_ref,
                self.runtime,
                require_turbo_all_green=True,
                expected_fingerprint=expected_fp,
            )
            if newly_accepted is True:
                self.record_accepted_project_memory(task_ref, updated)
        except Exception as exc:
            if _turbo_dispatch_fenced():
                return
            try:
                self.store.emit_event(
                    kind="workbench_sync",
                    project_id=detail.get("projectId") or "",
                    task_ref=task_ref,
                    text=f"turbo 自动合入冲突，保留在待验收状态: {redact_secrets_only(str(exc))[:240]}",
                    meta={"autoAcceptError": redact_secrets_only(str(exc))[:300], "status": "ready_to_accept"},
                    only_if_status="ready_to_accept",
                    require_active=True,
                    expected_fingerprint=expected_fp,
                )
            except Exception:
                pass
