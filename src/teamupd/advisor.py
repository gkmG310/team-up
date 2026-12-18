"""Stage 2 Read-Only Technical Advisor Consult for Team Up v0.3.3.

Design invariants (Murphy's Law):
- Only contract-verified OS/CLI read-only sandboxed roles (`codex`, `antigravity`)
  may serve as read-only advisors.
- Advisor ALWAYS runs in a throwaway isolated temp directory (`cwd = temp_dir`),
  NEVER in the worker's worktree, and NEVER receives `--add-dir <worktree>`.
- All diagnostic inputs (diff, verifyFailure, stack-trace source slices, repo-map)
  have host/worktree paths scrubbed to `<repo>`, are strictly bounded, symlink &
  hardlink (`st_nlink == 1`) checked, sensitive-filename filtered, and secret-redacted
  BEFORE line slicing/truncation.
- Advisor output MUST come from a verified terminal CLI summary (`parsed_ok=True`)
  and conform to strict JSON schema (`verdict` in {"patch_plan", "escalate_execution"})
  with every `patch_plan` step validated against the card's `exclusive_paths`.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import ctypes as ct
from dataclasses import dataclass, field
import codecs
from difflib import unified_diff
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Iterator

from trisession.cli_authenticode import verify_cli_publisher
from trisession.cli_contract import observe_cli_contract, verified_cli_version
from trisession.dispatch_spec import normalize_exclusive_path
from trisession.headless_job import run_headless_process
from trisession.lead_router import _is_safe_regular_file
from trisession.readable_diff import _PEM_BASE64_LINE_RE, _REDACTED, _redact_document_checked, redact_secrets_only

from .context_budget import extract_first_line_conclusion, render_bounded_block, summarize_handoff_context
from .runtime import WorktreeHandle, _path_within_allowed, _run_git, _run_git_bytes, _strip_dot_slash, safe_remove_tree_no_follow
from .workers import HostCliInfo, _child_env, _is_terminal_worker_event, parse_worker_output

# Only roles with contract-verified read-only sandboxes may serve as Stage 2 advisors.
ADVISOR_PRIORITY_ORDER: tuple[str, ...] = ("codex", "antigravity")
_NEGATIVE_ATTEST_TTL_SEC = 30.0
_REFRESH_COOLDOWN_SEC = 5.0
_PERIODIC_DISCOVERY_TTL_SEC = 60.0
_ADVISOR_CACHE_LOCK = threading.Lock()
# Maps (role, resolved_exe_str, size, mtime_ns, pinned_sha) -> {"sha256", "ok", "version", "reason", "checked_at"}
_ADVISOR_ATTEST_CACHE: dict[tuple[str, str, int, int, str], dict[str, Any]] = {}
_ADVISOR_REFRESH_STATE: dict[str, Any] = {"inflight": False, "last_started": 0.0, "last_discovery": 0.0}
_OS_PROTECTED_OWNER_SIDS: frozenset[str] = frozenset((
    "S-1-5-18",  # NT AUTHORITY\SYSTEM
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",  # NT SERVICE\TrustedInstaller
))

_MAX_DIFF_CHARS = 12_000
_MAX_VERIFY_CHARS = 1_500
_MAX_STACK_FILES = 3
_MAX_STACK_TOTAL_CHARS = 24_000
_MAX_STACK_READ_BYTES = 128 * 1024
_MAX_REPO_MAP_CHARS = 3_500
_MAX_PLAN_CHARS = 2_000
_MAX_STEPS = 8

_SENSITIVE_BASENAMES = frozenset((
    ".env", ".env.local", ".env.production", ".env.development",
    "id_rsa", "id_ed25519", "id_ecdsa", "credentials", "credentials.json",
))
_SENSITIVE_SUFFIXES = frozenset((
    ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".crt", ".cer", ".der",
))

_STACK_PATH_PATTERNS = (
    # Python traceback: File "path/to/file.py", line 42
    re.compile(r'File\s+"([^"\r\n]+?)"(?:,\s*line\s+(\d+))?'),
    # TypeScript / MSBuild: src/foo.ts(12,34): error TS...
    re.compile(r'(?<![A-Za-z0-9_.-])([A-Za-z0-9_./\\-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|json|css|html|go|rs))\((\d+),\d+\)'),
    # Pytest / Node / Jest / Ruff / Mypy: path/to/file.py:42(:10)?
    re.compile(r'(?<![A-Za-z0-9_.-])([A-Za-z0-9_./\\-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|json|css|html|go|rs)):(\d+)'),
)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)
_CTRL_WS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")


@dataclass
class AdvisorVerdict:
    verdict: str  # "patch_plan" | "escalate_execution"
    root_cause: str = ""
    steps: list[dict[str, str]] = field(default_factory=list)
    verify_hint: str = ""


@dataclass
class AdvisorOutcome:
    ok: bool
    advisor_role: str
    verdict: str  # "patch_plan" | "escalate_execution" | "fallback_escalate"
    reason_code: str
    duration_sec: float = 0.0
    plan_text: str = ""
    root_cause: str = ""
    raw_summary: str = ""


def _redact_full_text_checked(text: str, *, suffix: str = "") -> tuple[str, bool]:
    """Document-aware secret redaction returning `(redacted_text, ambiguous)`.

    When `ambiguous` is True (e.g. unclosed multiline secret/PEM/triple-quote), callers MUST
    omit the document content rather than emitting partially redacted text.
    """
    doc_redacted, ambiguous = _redact_document_checked(str(text or ""), suffix=suffix)
    if ambiguous:
        return "", True
    redacted = redact_secrets_only(doc_redacted)
    out_lines: list[str] = []
    for ln in redacted.splitlines():
        core = ln[1:] if ln.startswith(("+", "-", " ")) else ln
        if _PEM_BASE64_LINE_RE.match(core.strip()):
            prefix = ln[:1] if ln.startswith(("+", "-", " ")) else ""
            out_lines.append(f"{prefix}{_REDACTED}")
        else:
            out_lines.append(ln)
    return "\n".join(out_lines), False


def _redact_full_text(text: str, *, suffix: str = "") -> str:
    """Document-aware secret redaction (returns `[omitted: ambiguous]` if boundary is ambiguous)."""
    redacted, ambiguous = _redact_full_text_checked(text, suffix=suffix)
    if ambiguous:
        return _REDACTED
    return redacted


def _scrub_host_paths(text: str, roots: tuple[Path, ...] = ()) -> str:
    if not text or not roots:
        return text
    norm = text
    seen: set[str] = set()
    for root in roots:
        for cand in (root, root.resolve()):
            raw = str(cand).rstrip("\\/")
            if not raw:
                continue
            for variant in (raw, raw.replace("\\", "/")):
                key = variant.casefold()
                if key in seen:
                    continue
                seen.add(key)
                norm = re.sub(
                    re.escape(variant) + r"(?=[\\/]|$|\s|['\"`,;)\]}])",
                    "<repo>",
                    norm,
                    flags=re.IGNORECASE,
                )
    return norm


def _sanitize_full_text(text: str, *, scrub_roots: tuple[Path, ...] = ()) -> str:
    # Always redact FULL text BEFORE any truncation so secrets straddling the boundary cannot leak.
    cleaned = _redact_full_text(str(text or ""))
    if scrub_roots:
        cleaned = _scrub_host_paths(cleaned, scrub_roots)
    cleaned = _CTRL_WS_RE.sub(" ", cleaned).replace("\r\n", "\n").replace("\r", "\n").strip()
    return cleaned


def _sanitize_text(text: str, max_chars: int, *, scrub_roots: tuple[Path, ...] = ()) -> str:
    cleaned = _sanitize_full_text(text, scrub_roots=scrub_roots)
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 3)].rstrip() + "..."


def _is_link_or_reparse(path: Path) -> bool:
    try:
        st = path.lstat()
        return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


def _is_sensitive_filename(rel_posix: str) -> bool:
    name = Path(rel_posix).name.casefold()
    if name in _SENSITIVE_BASENAMES or name.startswith(".env."):
        return True
    if Path(name).suffix.casefold() in _SENSITIVE_SUFFIXES:
        return True
    return False


class _Win32Guid(ct.Structure):
    _fields_ = [
        ("Data1", ct.c_uint32),
        ("Data2", ct.c_uint16),
        ("Data3", ct.c_uint16),
        ("Data4", ct.c_ubyte * 8),
    ]


_FOLDERID_PROGRAM_FILES = _Win32Guid(
    0x905E63B6, 0xC1BF, 0x494E, (ct.c_ubyte * 8)(0xB2, 0x9C, 0x65, 0xB7, 0x32, 0xD3, 0xD2, 0x1A)
)


class _Win32HandleApi:
    def __init__(self) -> None:
        k32 = ct.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)
        self.create_file = k32.CreateFileW
        self.create_file.argtypes = [
            ct.c_wchar_p, ct.c_uint32, ct.c_uint32, ct.c_void_p,
            ct.c_uint32, ct.c_uint32, ct.c_void_p,
        ]
        self.create_file.restype = ct.c_void_p
        self.read_file = k32.ReadFile
        self.read_file.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_uint32, ct.POINTER(ct.c_uint32), ct.c_void_p]
        self.read_file.restype = ct.c_int
        self.set_fp = k32.SetFilePointerEx
        self.set_fp.argtypes = [ct.c_void_p, ct.c_int64, ct.POINTER(ct.c_int64), ct.c_uint32]
        self.set_fp.restype = ct.c_int
        self.close_handle = k32.CloseHandle
        self.close_handle.argtypes = [ct.c_void_p]
        self.close_handle.restype = ct.c_int
        self.get_final_path = k32.GetFinalPathNameByHandleW
        self.get_final_path.argtypes = [ct.c_void_p, ct.c_wchar_p, ct.c_uint32, ct.c_uint32]
        self.get_final_path.restype = ct.c_uint32
        self.local_free = k32.LocalFree
        self.local_free.argtypes = [ct.c_void_p]
        self.local_free.restype = ct.c_void_p
        self.get_pkg_path = getattr(k32, "GetPackagePathByFullName", None)
        if self.get_pkg_path is not None:
            self.get_pkg_path.argtypes = [ct.c_wchar_p, ct.POINTER(ct.c_uint32), ct.c_wchar_p]
            self.get_pkg_path.restype = ct.c_long

        adv = ct.WinDLL("advapi32.dll", use_last_error=True, winmode=0x800)
        self.get_security_info = adv.GetSecurityInfo
        self.get_security_info.argtypes = [
            ct.c_void_p, ct.c_uint32, ct.c_uint32,
            ct.POINTER(ct.c_void_p), ct.c_void_p, ct.c_void_p, ct.c_void_p,
            ct.POINTER(ct.c_void_p),
        ]
        self.get_security_info.restype = ct.c_uint32
        self.sid_to_str = adv.ConvertSidToStringSidW
        self.sid_to_str.argtypes = [ct.c_void_p, ct.POINTER(ct.c_wchar_p)]
        self.sid_to_str.restype = ct.c_int

        sh32 = ct.WinDLL("shell32.dll", use_last_error=True, winmode=0x800)
        self.sh_get_known_folder = sh32.SHGetKnownFolderPath
        self.sh_get_known_folder.argtypes = [ct.c_void_p, ct.c_uint32, ct.c_void_p, ct.POINTER(ct.c_wchar_p)]
        self.sh_get_known_folder.restype = ct.c_long
        ole32 = ct.WinDLL("ole32.dll", use_last_error=True, winmode=0x800)
        self.co_task_mem_free = ole32.CoTaskMemFree
        self.co_task_mem_free.argtypes = [ct.c_void_p]
        self.co_task_mem_free.restype = None


_WIN32_API: _Win32HandleApi | None = None
_WIN32_API_LOCK = threading.Lock()


def _win32_handle_api() -> _Win32HandleApi:
    global _WIN32_API
    if _WIN32_API is None:
        with _WIN32_API_LOCK:
            if _WIN32_API is None:
                _WIN32_API = _Win32HandleApi()
    return _WIN32_API


def _os_known_program_files(api: _Win32HandleApi | None = None) -> Path | None:
    """Resolve OS-authoritative Program Files path via SHGetKnownFolderPath (ignores process env)."""
    if os.name != "nt":
        return None
    wapi = api or _win32_handle_api()
    out_ptr = ct.c_wchar_p()
    try:
        hr = wapi.sh_get_known_folder(ct.byref(_FOLDERID_PROGRAM_FILES), 0, None, ct.byref(out_ptr))
        if hr != 0 or not out_ptr.value:
            return None
        return Path(out_ptr.value).resolve()
    except (OSError, AttributeError):
        return None
    finally:
        if out_ptr.value:
            try:
                wapi.co_task_mem_free(out_ptr)
            except Exception:
                pass


def _os_appx_package_root() -> Path | None:
    """Read OS-managed HKLM AppX PackageRoot registry anchor (read-only to non-admins)."""
    if os.name != "nt":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Appx") as key:
            val, val_type = winreg.QueryValueEx(key, "PackageRoot")
        if val_type not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(val, str) or not val.strip():
            return None
        return Path(val.strip()).resolve()
    except OSError:
        return None


def _handle_final_path(api: _Win32HandleApi, handle: int) -> str | None:
    """Return normalized local drive path from an open Windows HANDLE via GetFinalPathNameByHandleW."""
    cap = 512
    for _ in range(3):
        buf = ct.create_unicode_buffer(cap)
        n = int(api.get_final_path(ct.c_void_p(handle), buf, cap, 0))
        if n == 0:
            return None
        if n < cap:
            raw = buf.value
            if raw.startswith("\\\\?\\UNC\\") or not raw.startswith("\\\\?\\"):
                return None
            return os.path.normcase(raw[4:])
        cap = n + 16
    return None


def _handle_owner_sid(api: _Win32HandleApi, handle: int) -> str | None:
    """Return owner SID string bound directly to an open Windows HANDLE via GetSecurityInfo."""
    owner_ptr = ct.c_void_p()
    sd_ptr = ct.c_void_p()
    try:
        rc = int(api.get_security_info(ct.c_void_p(handle), 1, 1, ct.byref(owner_ptr), None, None, None, ct.byref(sd_ptr)))
        if rc != 0 or not owner_ptr.value:
            return None
        sid_ptr = ct.c_wchar_p()
        try:
            if not api.sid_to_str(owner_ptr, ct.byref(sid_ptr)) or not sid_ptr.value:
                return None
            return str(sid_ptr.value)
        finally:
            if sid_ptr.value:
                api.local_free(sid_ptr)
    finally:
        if sd_ptr.value:
            api.local_free(sd_ptr)


def _os_registered_package_path(api: _Win32HandleApi, pkg_full_name: str) -> str | None:
    """Query Windows AppX Package Manager for the registered path of `pkg_full_name`."""
    if not pkg_full_name or api.get_pkg_path is None:
        return None
    plen = ct.c_uint32(0)
    rc = int(api.get_pkg_path(pkg_full_name, ct.byref(plen), None))
    if rc != 122 or plen.value <= 1 or plen.value > 4096:
        return None
    buf = ct.create_unicode_buffer(int(plen.value))
    rc2 = int(api.get_pkg_path(pkg_full_name, ct.byref(plen), buf))
    if rc2 != 0 or not buf.value:
        return None
    try:
        return os.path.normcase(str(Path(buf.value).resolve()))
    except OSError:
        return None


def _is_trusted_advisor_location(role: str, exe_path: Path) -> bool:
    """Verify official install root on Windows (POSIX requires explicit SHA-256 pin; no heuristic)."""
    if os.name != "nt":
        return False
    try:
        resolved = exe_path.resolve(strict=True)
    except OSError:
        return False
    low = str(resolved).replace("\\", "/").casefold()
    if role == "codex":
        known_pf = _os_known_program_files()
        if known_pf is None:
            return False
        prog_files = str(known_pf).replace("\\", "/").casefold().rstrip("/")
        prefix = f"{prog_files}/windowsapps/openai.codex_"
        return low.startswith(prefix) and low.endswith("/app/resources/codex.exe")
    if role == "antigravity":
        home_agy = str((Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe").resolve()).replace("\\", "/").casefold()
        return low == home_agy
    return False


def _hash_win32_handle(api: _Win32HandleApi, handle: int) -> str:
    """Hash bytes directly from an already-open non-share-write/delete Windows HANDLE."""
    zero = ct.c_int64(0)
    if not api.set_fp(ct.c_void_p(handle), 0, ct.byref(zero), 0):
        raise OSError("SetFilePointerEx failed")
    buf = ct.create_string_buffer(65536)
    read_n = ct.c_uint32(0)
    h = hashlib.sha256()
    while True:
        ok = api.read_file(ct.c_void_p(handle), buf, len(buf), ct.byref(read_n), None)
        if not ok:
            raise OSError("ReadFile failed")
        if read_n.value == 0:
            break
        h.update(buf.raw[: read_n.value])
    api.set_fp(ct.c_void_p(handle), 0, ct.byref(zero), 0)
    return h.hexdigest().lower()


def _verify_authenticode_handle(role: str, resolved_path: Path, handle: int) -> bool:
    """Verify exact official publisher DN directly against an open non-share-write/delete Windows HANDLE."""
    try:
        verify_cli_publisher(role, resolved_path, int(handle))
        return True
    except (ValueError, OSError):
        return False


def _is_verified_windowsapps_dir(
    api: _Win32HandleApi,
    parent: Path,
    child_dir: Path | None,
    child_handle: int | None,
) -> bool:
    """Prove `parent` is the OS-managed protected WindowsApps root via kernel identity & protection checks.

    Never reads mutable process `ProgramFiles`. Requires ALL of:
    1. OS KnownFolder (`FOLDERID_ProgramFiles`) and HKLM `Appx\\PackageRoot` both resolve to `parent`.
    2. `os.lstat(parent)` confirms non-reparse directory.
    3. Already-held `child_handle` physically resolves via `GetFinalPathNameByHandleW` to `<PackageRoot>\\<pkg>`,
       is owned by an OS-protected SID (`SYSTEM` / `TrustedInstaller`) via `GetSecurityInfo`, and matches
       Windows AppX `GetPackagePathByFullName(<pkg>)`.
    4. Enclosing `Program Files` handle physically resolves to `FOLDERID_ProgramFiles` and is owned by an
       OS-protected SID (`TrustedInstaller` / `SYSTEM`).
    """
    if os.name != "nt" or child_dir is None or child_handle is None:
        return False
    try:
        known_pf = _os_known_program_files(api)
        appx_root = _os_appx_package_root()
        if known_pf is None or appx_root is None:
            return False
        expected_wa = (known_pf / "WindowsApps").resolve()
        norm_wa = os.path.normcase(str(expected_wa))
        if norm_wa != os.path.normcase(str(appx_root)):
            return False
        if norm_wa != os.path.normcase(str(parent.resolve())):
            return False
        if child_dir.parent != parent:
            return False

        st = os.lstat(parent)
        if not stat.S_ISDIR(st.st_mode) or (getattr(st, "st_file_attributes", 0) & 0x400):
            return False

        # Handle-bound physical identity + OS owner + AppX registration on the enclosed package directory
        expected_child = os.path.normcase(str((expected_wa / child_dir.name).resolve()))
        child_final = _handle_final_path(api, child_handle)
        if not child_final or child_final != expected_child:
            return False
        child_owner = _handle_owner_sid(api, child_handle)
        if child_owner not in _OS_PROTECTED_OWNER_SIDS:
            return False
        reg_pkg_path = _os_registered_package_path(api, child_dir.name)
        if not reg_pkg_path or reg_pkg_path != child_final:
            return False

        # Handle-bound physical identity + OS owner on the enclosing Program Files root
        invalid_handle = ct.c_void_p(-1).value
        pf_h = api.create_file(
            str(known_pf),
            0x00020080,  # FILE_READ_ATTRIBUTES | READ_CONTROL
            0x00000003,  # FILE_SHARE_READ | FILE_SHARE_WRITE (NO FILE_SHARE_DELETE)
            None,
            3,           # OPEN_EXISTING
            0x02000000,  # FILE_FLAG_BACKUP_SEMANTICS
            None,
        )
        if not pf_h or pf_h == invalid_handle:
            return False
        try:
            pf_final = _handle_final_path(api, int(pf_h))
            if not pf_final or pf_final != os.path.normcase(str(known_pf)):
                return False
            pf_owner = _handle_owner_sid(api, int(pf_h))
            return pf_owner in _OS_PROTECTED_OWNER_SIDS
        finally:
            api.close_handle(ct.c_void_p(int(pf_h)))
    except (OSError, AttributeError):
        return False


@contextmanager
def _hold_verified_advisor_exe(
    cli: HostCliInfo | None,
    *,
    publisher_verifier: Callable[[str, Path, int], bool] | None = None,
) -> Iterator[tuple[dict[str, Any] | None, str]]:
    """Open, verify, and keep the advisor executable pinned (no write/delete sharing) through probe/launch.

    Caller exceptions raised inside the `with` block propagate unmodified while all handles
    are always closed in `finally:`.
    """
    if not cli or not cli.configured or not cli.exe or cli.role not in ADVISOR_PRIORITY_ORDER:
        yield None, "advisor_cli_unconfigured"
        return
    if cli.status != "ready":
        yield None, f"advisor_cli_{cli.status or 'not_ready'}"
        return
    exe_path = Path(cli.exe)
    if not _is_safe_regular_file(exe_path):
        yield None, "advisor_exe_untrusted_path"
        return

    pinned_sha = str((cli.extra or {}).get("sha256") or "").strip().lower()
    if not pinned_sha and not _is_trusted_advisor_location(cli.role, exe_path):
        yield None, "advisor_exe_untrusted_location"
        return

    try:
        resolved = exe_path.resolve(strict=True)
    except OSError:
        yield None, "advisor_exe_missing"
        return

    if os.name == "nt":
        api = _win32_handle_api()
        invalid_handle = ct.c_void_p(-1).value
        dir_handles: list[int] = []
        file_handle: int | None = None
        held_payload: dict[str, Any] | None = None
        fail_reason = "ok"
        try:
            # Phase 1: open & verify (all OSError handling strictly BEFORE yield!)
            try:
                prev_parent: Path | None = None
                prev_dh: int | None = None
                for parent in resolved.parents:
                    if parent == parent.parent:
                        break
                    dh = api.create_file(
                        str(parent),
                        0x00020080,  # FILE_READ_ATTRIBUTES | READ_CONTROL
                        0x00000003,  # FILE_SHARE_READ | FILE_SHARE_WRITE (NO FILE_SHARE_DELETE)
                        None,
                        3,           # OPEN_EXISTING
                        0x02000000,  # FILE_FLAG_BACKUP_SEMANTICS
                        None,
                    )
                    if dh and dh != invalid_handle:
                        dh_int = int(dh)
                        dir_handles.append(dh_int)
                        prev_parent = parent
                        prev_dh = dh_int
                    else:
                        err = ct.get_last_error()
                        # Only tolerate WinError 5 on the OS-verified TrustedInstaller/SYSTEM WindowsApps root for codex
                        if err == 5 and cli.role == "codex" and _is_verified_windowsapps_dir(api, parent, prev_parent, prev_dh):
                            prev_parent = parent
                            prev_dh = None
                            continue
                        fail_reason = "advisor_ancestor_guard_failed"
                        break

                if fail_reason == "ok":
                    fh = api.create_file(
                        str(resolved),
                        0x80000000,  # GENERIC_READ
                        0x00000001,  # FILE_SHARE_READ ONLY (blocks all concurrent writes, renames, deletes)
                        None,
                        3,           # OPEN_EXISTING
                        0x00000080,  # FILE_ATTRIBUTE_NORMAL
                        None,
                    )
                    if not fh or fh == invalid_handle:
                        fail_reason = "advisor_exe_open_failed"
                    else:
                        file_handle = int(fh)
                        if not _is_safe_regular_file(resolved):
                            fail_reason = "advisor_exe_untrusted_path"
                        else:
                            st = resolved.stat()
                            sha256_hex = _hash_win32_handle(api, file_handle)
                            if pinned_sha and sha256_hex != pinned_sha:
                                fail_reason = "advisor_exe_pin_mismatch"
                            elif not pinned_sha:
                                pub_fn = publisher_verifier or _verify_authenticode_handle
                                if not pub_fn(cli.role, resolved, file_handle):
                                    fail_reason = "advisor_publisher_unverified"
                            if fail_reason == "ok":
                                held_payload = {
                                    "path": resolved,
                                    "sha256": sha256_hex,
                                    "size": int(st.st_size),
                                    "mtime_ns": int(st.st_mtime_ns),
                                    "pinned_sha": pinned_sha,
                                    "handle": file_handle,
                                }
            except OSError:
                held_payload = None
                fail_reason = "advisor_exe_open_failed"

            # Phase 2: yield OUTSIDE any OSError handler so caller exceptions propagate unmodified!
            yield held_payload, fail_reason
        finally:
            if file_handle is not None:
                api.close_handle(ct.c_void_p(file_handle))
            for dh in dir_handles:
                api.close_handle(ct.c_void_p(dh))
        return

    # POSIX: pin-only fail-closed via O_NOFOLLOW fd held open through use
    if not pinned_sha:
        yield None, "advisor_exe_untrusted_location"
        return
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd: int | None = None
    held_payload = None
    fail_reason = "ok"
    try:
        try:
            fd = os.open(str(resolved), flags)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                fail_reason = "advisor_exe_untrusted_path"
            else:
                h = hashlib.sha256()
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    h.update(chunk)
                sha256_hex = h.hexdigest().lower()
                if sha256_hex != pinned_sha:
                    fail_reason = "advisor_exe_pin_mismatch"
                else:
                    held_payload = {
                        "path": resolved,
                        "sha256": sha256_hex,
                        "size": int(st.st_size),
                        "mtime_ns": int(st.st_mtime_ns),
                        "pinned_sha": pinned_sha,
                        "handle": fd,
                    }
        except OSError:
            held_payload = None
            fail_reason = "advisor_exe_open_failed"

        yield held_payload, fail_reason
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _stat_cache_key(cli: HostCliInfo) -> tuple[str, str, int, int, str] | None:
    if not cli or not cli.configured or not cli.exe or cli.role not in ADVISOR_PRIORITY_ORDER or cli.status != "ready":
        return None
    exe_path = Path(cli.exe)
    if not _is_safe_regular_file(exe_path):
        return None
    try:
        resolved = exe_path.resolve(strict=True)
        st = resolved.stat()
    except OSError:
        return None
    pinned_sha = str((cli.extra or {}).get("sha256") or "").strip().lower()
    return (cli.role, str(resolved), int(st.st_size), int(st.st_mtime_ns), pinned_sha)


def _record_attest_cache(stat_key: tuple[str, str, int, int, str], *, sha256: str, ok: bool, version: str, reason: str) -> None:
    with _ADVISOR_CACHE_LOCK:
        if len(_ADVISOR_ATTEST_CACHE) >= 48 and stat_key not in _ADVISOR_ATTEST_CACHE:
            _ADVISOR_ATTEST_CACHE.pop(next(iter(_ADVISOR_ATTEST_CACHE)))
        _ADVISOR_ATTEST_CACHE[stat_key] = {
            "sha256": sha256,
            "ok": ok,
            "version": version,
            "reason": reason,
            "checked_at": time.monotonic(),
        }


def _attest_held_identity(
    role: str,
    held: dict[str, Any],
    *,
    contract_observer: Callable[[str, Path], Any] | None = None,
    use_cache: bool = True,
) -> tuple[bool, str]:
    stat_key = (role, str(held["path"]), held["size"], held["mtime_ns"], held["pinned_sha"])
    if use_cache and contract_observer is None:
        now_m = time.monotonic()
        with _ADVISOR_CACHE_LOCK:
            cached = _ADVISOR_ATTEST_CACHE.get(stat_key)
        if cached is not None and cached.get("sha256") == held["sha256"]:
            is_ok = bool(cached["ok"])
            expired_neg = (not is_ok) and ((now_m - float(cached.get("checked_at", 0.0))) >= _NEGATIVE_ATTEST_TTL_SEC)
            if not expired_neg:
                return is_ok, str(cached["reason"])

    version_str = ""
    try:
        if contract_observer is not None:
            res = contract_observer(role, held["path"])
            if isinstance(res, str) and res.strip():
                version_str = res.strip()
            else:
                return False, "advisor_readonly_flags_missing"
        else:
            identity = {
                "path": held["path"],
                "pin_digest": held["sha256"],
                "version": "unprobed",
                "trust_mode": "observed",
            }
            version_str = str(verified_cli_version(role, identity) or "").strip()
            if not version_str:
                raise ValueError("cli_incompatible_flags")
    except Exception:
        if use_cache and contract_observer is None:
            _record_attest_cache(stat_key, sha256=held["sha256"], ok=False, version="", reason="advisor_contract_unverified")
        return False, "advisor_contract_unverified"

    if use_cache and contract_observer is None:
        _record_attest_cache(stat_key, sha256=held["sha256"], ok=True, version=version_str, reason="ok")
    return True, "ok"


def verify_advisor_cli_contract(
    cli: HostCliInfo | None,
    *,
    contract_observer: Callable[[str, Path], Any] | None = None,
    publisher_verifier: Callable[[str, Path, int], bool] | None = None,
    allow_probe: bool = True,
) -> tuple[bool, str]:
    """Fail-closed handle-bound executable identity + CLI read-only contract attestation.

    When `allow_probe=False`, reads only cached attestations (non-blocking for HTTP handlers).
    Failed probe results expire after `_NEGATIVE_ATTEST_TTL_SEC` (30s) so transient errors recover.
    """
    if not cli or not cli.configured or not cli.exe or cli.role not in ADVISOR_PRIORITY_ORDER:
        return False, "advisor_cli_unconfigured"
    if cli.status != "ready":
        return False, f"advisor_cli_{cli.status or 'not_ready'}"

    stat_key = _stat_cache_key(cli)
    if stat_key is not None and contract_observer is None and publisher_verifier is None:
        now_m = time.monotonic()
        with _ADVISOR_CACHE_LOCK:
            cached = _ADVISOR_ATTEST_CACHE.get(stat_key)
        if cached is not None:
            is_ok = bool(cached["ok"])
            expired_neg = (not is_ok) and allow_probe and ((now_m - float(cached.get("checked_at", 0.0))) >= _NEGATIVE_ATTEST_TTL_SEC)
            if not expired_neg:
                return is_ok, str(cached["reason"])
        if not allow_probe:
            return False, "advisor_contract_unprobed"
    elif not allow_probe:
        return False, "advisor_contract_unprobed"

    with _hold_verified_advisor_exe(cli, publisher_verifier=publisher_verifier) as (held, reason):
        if held is None:
            if stat_key is not None and reason == "advisor_publisher_unverified" and contract_observer is None and publisher_verifier is None:
                _record_attest_cache(stat_key, sha256="", ok=False, version="", reason=reason)
            return False, reason
        return _attest_held_identity(
            cli.role,
            held,
            contract_observer=contract_observer,
            use_cache=(contract_observer is None and publisher_verifier is None),
        )


def schedule_advisor_refresh_if_needed(
    clis: dict[str, HostCliInfo],
    *,
    refresh_clis_fn: Callable[[], dict[str, HostCliInfo]] | None = None,
) -> bool:
    """Schedule a bounded background refresh for unprobed, vanished/upgraded, or expired-negative advisor CLIs."""
    now_m = time.monotonic()
    need_refresh = False
    with _ADVISOR_CACHE_LOCK:
        if _ADVISOR_REFRESH_STATE["inflight"] or (now_m - float(_ADVISOR_REFRESH_STATE["last_started"])) < _REFRESH_COOLDOWN_SEC:
            return False
        for role in ADVISOR_PRIORITY_ORDER:
            info = clis.get(role)
            if not info or not info.configured or not info.exe or info.status != "ready":
                # Missing/vanished role can recover after Store upgrade if refresh_clis_fn is available (bounded by negative TTL)
                if refresh_clis_fn is not None and (now_m - float(_ADVISOR_REFRESH_STATE["last_started"])) >= _NEGATIVE_ATTEST_TTL_SEC:
                    need_refresh = True
                    break
                continue
            sk = _stat_cache_key(info)
            if sk is None:
                # Configured path vanished on disk (e.g., Store package upgrade changed directory) -> rediscover off HTTP thread
                if refresh_clis_fn is not None:
                    need_refresh = True
                    break
                continue
            cached = _ADVISOR_ATTEST_CACHE.get(sk)
            if cached is None:
                need_refresh = True
                break
            if (not cached.get("ok")) and (now_m - float(cached.get("checked_at", 0.0))) >= _NEGATIVE_ATTEST_TTL_SEC:
                need_refresh = True
                break
        if (
            not need_refresh
            and refresh_clis_fn is not None
            and (now_m - float(_ADVISOR_REFRESH_STATE.get("last_discovery", 0.0))) >= _PERIODIC_DISCOVERY_TTL_SEC
        ):
            # Bounded periodic discovery on the existing background lane detects side-by-side Store upgrades
            # even while older cached binaries remain present and healthy (0 spawns if paths are unchanged).
            need_refresh = True
        if not need_refresh:
            return False
        _ADVISOR_REFRESH_STATE["inflight"] = True
        _ADVISOR_REFRESH_STATE["last_started"] = now_m
        if refresh_clis_fn is not None:
            _ADVISOR_REFRESH_STATE["last_discovery"] = now_m

    snapshot_clis = dict(clis)

    def _bg() -> None:
        try:
            target_clis = snapshot_clis
            if refresh_clis_fn is not None:
                try:
                    refreshed = refresh_clis_fn()
                    if isinstance(refreshed, dict) and refreshed:
                        target_clis = dict(refreshed)
                except Exception:
                    pass
            warm_advisor_contracts(target_clis)
        finally:
            with _ADVISOR_CACHE_LOCK:
                _ADVISOR_REFRESH_STATE["inflight"] = False

    threading.Thread(target=_bg, name="teamupd-advisor-refresh", daemon=True).start()
    return True


def get_cached_advisor_readiness(
    clis: dict[str, HostCliInfo],
    *,
    contract_verifier: Callable[[HostCliInfo], tuple[bool, str]] | None = None,
    trigger_refresh: bool = False,
    refresh_clis_fn: Callable[[], dict[str, HostCliInfo]] | None = None,
) -> list[str]:
    """Non-blocking cached advisor readiness check for `/api/ops/status` (zero synchronous subprocess spawns)."""
    if trigger_refresh and contract_verifier is None:
        schedule_advisor_refresh_if_needed(clis, refresh_clis_fn=refresh_clis_fn)
    ready_roles: list[str] = []
    for role in ADVISOR_PRIORITY_ORDER:
        info = clis.get(role)
        if not info or not info.configured or not info.exe or info.status != "ready":
            continue
        if contract_verifier is not None:
            ok, _ = contract_verifier(info)
        else:
            ok, _ = verify_advisor_cli_contract(info, allow_probe=False)
        if ok:
            ready_roles.append(role)
    return ready_roles


def warm_advisor_contracts(clis: dict[str, HostCliInfo]) -> list[str]:
    """Warm advisor CLI contract attestations off the HTTP request thread (called on daemon start)."""
    verified: list[str] = []
    for role in ADVISOR_PRIORITY_ORDER:
        info = clis.get(role)
        if not info or not info.configured or not info.exe or info.status != "ready":
            continue
        ok, _ = verify_advisor_cli_contract(info, allow_probe=True)
        if ok:
            verified.append(role)
    return verified


def select_advisor_role(
    clis: dict[str, HostCliInfo],
    *,
    failing_role: str,
    quota_score_fn: Callable[[str], float] | None = None,
    min_quota_score: float = 5.0,
    contract_verifier: Callable[[HostCliInfo], tuple[bool, str]] | None = None,
) -> str | None:
    """Pick the highest-priority contract-verified read-only advisor distinct from `failing_role`."""
    failing_low = (failing_role or "").strip().lower()
    verifier = contract_verifier or verify_advisor_cli_contract
    for role in ADVISOR_PRIORITY_ORDER:
        if role == failing_low:
            continue
        info = clis.get(role)
        if not info or not info.configured or not info.exe or info.status != "ready":
            continue
        if quota_score_fn is not None:
            try:
                q = float(quota_score_fn(role))
                if q <= min_quota_score:
                    continue
            except Exception:
                pass
        ok_contract, _ = verifier(info)
        if not ok_contract:
            continue
        return role
    return None


def _resolve_worktree_rel_path(
    worktree_dir: Path,
    raw_candidate: str,
    *,
    linked_mounts: list[str] | None = None,
) -> tuple[str, Path] | None:
    raw = str(raw_candidate or "").strip().strip("'\"")
    if not raw or "\x00" in raw:
        return None
    norm = raw.replace("\\", "/")
    wt_resolved = worktree_dir.resolve()
    for base_cand in (wt_resolved, worktree_dir):
        wt_norm = str(base_cand).replace("\\", "/").rstrip("/")
        if wt_norm and norm.casefold().startswith(wt_norm.casefold() + "/"):
            norm = norm[len(wt_norm) + 1 :]
            break
    # Handle Windows 8.3 short paths (e.g. ADMINI~1) safely without bypassing containment
    p_raw = Path(norm)
    if p_raw.is_absolute() or p_raw.drive:
        if ".." in p_raw.parts:
            return None
        try:
            rel_from_wt = p_raw.resolve(strict=False).relative_to(wt_resolved)
            norm = rel_from_wt.as_posix()
        except (OSError, ValueError):
            return None
    norm = _strip_dot_slash(norm)
    p = Path(norm)
    if not norm or p.is_absolute() or p.drive or p.root or ".." in p.parts:
        return None
    rel_posix = p.as_posix()
    low = rel_posix.casefold()
    if low == ".git" or low.startswith(".git/") or low == ".teamup" or low.startswith(".teamup/"):
        return None
    if _is_sensitive_filename(rel_posix):
        return None
    mount_exact = {_strip_dot_slash(m.replace("\\", "/")).rstrip("/").casefold() for m in (linked_mounts or []) if m}
    mount_prefixes = tuple(m + "/" for m in mount_exact if m)
    if low in mount_exact or (mount_prefixes and low.startswith(mount_prefixes)):
        return None

    cur = wt_resolved
    try:
        for part in p.parts:
            cur = cur / part
            if _is_link_or_reparse(cur):
                return None
        resolved = cur.resolve(strict=True)
        resolved.relative_to(wt_resolved)
        if not resolved.is_file():
            return None
        st = resolved.stat()
        # Reject NTFS/POSIX hardlinks (st_nlink != 1) to prevent exfiltrating linked host files
        if st.st_nlink != 1:
            return None
        return rel_posix, resolved
    except (OSError, ValueError):
        return None


def extract_stack_file_slices(
    worktree_dir: Path,
    verify_output: str,
    *,
    linked_mounts: list[str] | None = None,
    max_files: int = _MAX_STACK_FILES,
    max_total_chars: int = _MAX_STACK_TOTAL_CHARS,
) -> list[tuple[str, str]]:
    """Extract up to `max_files` bounded, secret-redacted source slices referenced in verifyFailure."""
    if not verify_output or not worktree_dir.is_dir():
        return []
    candidates: list[tuple[str, int | None]] = []
    seen_rel: set[str] = set()
    for pat in _STACK_PATH_PATTERNS:
        for m in pat.finditer(verify_output):
            raw_path = m.group(1)
            line_no = int(m.group(2)) if m.lastindex and m.lastindex >= 2 and m.group(2) and m.group(2).isdigit() else None
            resolved = _resolve_worktree_rel_path(worktree_dir, raw_path, linked_mounts=linked_mounts)
            if resolved is None:
                continue
            rel, _ = resolved
            low = rel.casefold()
            if low in seen_rel:
                continue
            seen_rel.add(low)
            candidates.append((rel, line_no))
            if len(candidates) >= max_files:
                break
        if len(candidates) >= max_files:
            break

    slices: list[tuple[str, str]] = []
    budget = max(0, int(max_total_chars))
    per_file_cap = max(2000, budget // max(1, len(candidates)))
    for rel, line_no in candidates:
        if budget <= 200:
            break
        resolved = _resolve_worktree_rel_path(worktree_dir, rel, linked_mounts=linked_mounts)
        if resolved is None:
            continue
        _, full = resolved
        try:
            with full.open("rb") as fh:
                raw_bytes = fh.read(_MAX_STACK_READ_BYTES)
            if b"\x00" in raw_bytes[:4096]:
                continue
            # Document-aware full-buffer redaction BEFORE line-window slicing; omit if boundary is ambiguous
            redacted_full, ambiguous = _redact_full_text_checked(
                raw_bytes.decode("utf-8", errors="replace"),
                suffix=Path(rel).suffix.casefold(),
            )
            if ambiguous:
                continue
        except OSError:
            continue
        lines = redacted_full.splitlines()
        if line_no and len(lines) > 120:
            start = max(1, line_no - 45)
            end = min(len(lines), line_no + 45)
            numbered = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1))
        else:
            numbered = "\n".join(f"{idx}: {ln}" for idx, ln in enumerate(lines[:180], 1))
        cap = min(per_file_cap, budget)
        snippet = _sanitize_text(numbered, cap)
        if snippet:
            slices.append((rel, snippet))
            budget -= len(snippet)
    return slices


def _cap_rel_path(safe_rel: str, max_len: int) -> str:
    if len(safe_rel) <= max_len:
        return safe_rel
    if max_len <= 5:
        return safe_rel[: max(0, max_len)]
    head = (max_len - 3) // 3
    tail = max_len - 3 - head
    return f"{safe_rel[:head]}...{safe_rel[-tail:]}"


def _marker_reason_info(marker_text: str) -> tuple[str, str]:
    reason_line = ""
    for ln in str(marker_text or "").splitlines():
        s = ln.strip()
        if s.startswith("# [omitted"):
            reason_line = s
            break
    if not reason_line:
        reason_line = "# [omitted]"
    reason_tag = "omitted"
    if "exceeds" in marker_text:
        reason_tag = "exceeds 256 KiB inspection limit"
    elif "ambiguous" in marker_text:
        reason_tag = "ambiguous redaction boundary"
    elif "redacted" in marker_text:
        reason_tag = "redacted or whitespace-only"
    return reason_line, reason_tag


def _format_compact_marker(
    rel: str,
    reason_tag: str,
    *,
    section_kind: str,
    scrub_roots: tuple[Path, ...],
    max_len: int,
) -> str | None:
    prefix = f"# [omitted {section_kind}]: "
    suffix = f" ({reason_tag})"
    path_cap = min(180, max_len - len(prefix) - len(suffix))
    if path_cap < 12:
        return None
    safe_rel = _sanitize_text(rel, 1024, scrub_roots=scrub_roots)
    if not safe_rel:
        return None
    return f"{prefix}{_cap_rel_path(safe_rel, path_cap)}{suffix}"


def _format_full_or_compact_marker(
    rel: str,
    marker_text: str,
    *,
    section_kind: str,
    scrub_roots: tuple[Path, ...],
    max_len: int,
) -> str | None:
    reason_line, reason_tag = _marker_reason_info(marker_text)
    safe_reason = _sanitize_text(reason_line, 160, scrub_roots=scrub_roots)
    safe_rel = _sanitize_text(rel, 1024, scrub_roots=scrub_roots)
    if not safe_rel:
        return None
    if section_kind == "untracked":
        full_block = f"--- /dev/null\n+++ b/{safe_rel}\n{safe_reason}"
    else:
        full_block = f"--- a/{safe_rel}\n+++ b/{safe_rel}\n{safe_reason}"
    if len(full_block) <= min(max_len, 600):
        return full_block
    return _format_compact_marker(
        rel,
        reason_tag,
        section_kind=section_kind,
        scrub_roots=scrub_roots,
        max_len=min(max_len, 240),
    )


def _assemble_budgeted_diff_section(
    preview_items: list[tuple[str, str]],
    marker_blocks: list[tuple[str, str]],
    extra_paths: list[str],
    budget: int,
    *,
    scrub_roots: tuple[Path, ...],
    section_kind: str,
) -> str:
    """Assemble a diff section strictly within `budget` while NEVER dropping priority markers or changed filenames."""
    if budget <= 0 or (not preview_items and not marker_blocks and not extra_paths):
        return ""

    # 1. Render complete priority markers (never truncating reason text); overflowed markers enter omitted_paths.
    min_footer_reserve = min(320, max(120, budget // 5)) if budget >= 160 else 0
    if preview_items:
        max_marker_budget = min(budget, max(320, int(budget * 0.55)))
    elif extra_paths:
        max_marker_budget = max(0, budget - min_footer_reserve)
    else:
        max_marker_budget = budget

    overflow_marker_paths: list[str] = []
    full_entries: list[tuple[str, str | None]] = [
        (
            rel,
            _format_full_or_compact_marker(
                rel,
                marker_text,
                section_kind=section_kind,
                scrub_roots=scrub_roots,
                max_len=max_marker_budget,
            ),
        )
        for rel, marker_text in marker_blocks
    ]
    all_full_ok = all(txt is not None for _, txt in full_entries)
    full_markers_text = "\n".join(str(txt) for _, txt in full_entries if txt)
    if all_full_ok and len(full_markers_text) <= max_marker_budget:
        markers_text = full_markers_text
    else:
        compact_entries: list[tuple[str, str | None]] = [
            (
                rel,
                _format_compact_marker(
                    rel,
                    _marker_reason_info(marker_text)[1],
                    section_kind=section_kind,
                    scrub_roots=scrub_roots,
                    max_len=min(240, max_marker_budget),
                ),
            )
            for rel, marker_text in marker_blocks
        ]
        all_compact_ok = all(txt is not None for _, txt in compact_entries)
        all_compact_text = "\n".join(str(txt) for _, txt in compact_entries if txt)
        if all_compact_ok and len(all_compact_text) <= max_marker_budget:
            markers_text = all_compact_text
        else:
            # Reserve explicit footer room so dropped/unfit markers are always counted & reported cleanly
            marker_cap = max(0, min(max_marker_budget, budget - min_footer_reserve))
            kept_marker_lines: list[str] = []
            used_marker_chars = 0
            for idx, (rel, marker_text) in enumerate(marker_blocks):
                line = _format_compact_marker(
                    rel,
                    _marker_reason_info(marker_text)[1],
                    section_kind=section_kind,
                    scrub_roots=scrub_roots,
                    max_len=min(240, marker_cap),
                )
                if not line:
                    overflow_marker_paths.extend(p for p, _ in marker_blocks[idx:])
                    break
                sep_len = 1 if kept_marker_lines else 0
                if used_marker_chars + sep_len + len(line) <= marker_cap:
                    kept_marker_lines.append(line)
                    used_marker_chars += sep_len + len(line)
                else:
                    overflow_marker_paths.extend(p for p, _ in marker_blocks[idx:])
                    break
            markers_text = "\n".join(kept_marker_lines)

    marker_reserve = (len(markers_text) + 1) if markers_text else 0
    omitted_paths: list[str] = list(overflow_marker_paths) + list(extra_paths)

    # Reserve conservative footer space whenever omitted_paths exist or multiple previews might overflow
    if omitted_paths or len(preview_items) > 8:
        footer_reserve = min(650, max(220, (len(omitted_paths) + max(0, len(preview_items) - 6)) * 42 + 96))
    else:
        footer_reserve = 0
    if marker_reserve + footer_reserve > budget:
        footer_reserve = max(0, budget - marker_reserve)

    # 2. Distribute remaining preview budget fairly with NO overcommitting floor; carry unused slack forward.
    rem = max(0, budget - marker_reserve - footer_reserve)
    kept_previews: list[str] = []
    for idx, (rel, raw_block) in enumerate(preview_items):
        left = len(preview_items) - idx
        share = rem // max(1, left)
        if share < 140:
            omitted_paths.extend(p for p, _ in preview_items[idx:])
            break
        block_limit = share - 1  # leave 1 char for joining newline
        clean_block = _sanitize_text(raw_block, block_limit, scrub_roots=scrub_roots)
        if not clean_block:
            continue
        if len(clean_block) + 1 <= rem:
            kept_previews.append(clean_block)
            rem -= len(clean_block) + 1
        else:
            omitted_paths.extend(p for p, _ in preview_items[idx:])
            break

    # 3. Build explicit compact summary footer for any omitted / overflowed changed files.
    previews_text = "\n".join(kept_previews)
    used_before_footer = (len(previews_text) + 1 if previews_text else 0) + marker_reserve
    footer_text = ""
    if omitted_paths:
        footer_budget = max(0, budget - used_before_footer)
        if footer_budget >= 48:
            prefix = f"# [omitted {section_kind} changed files ({len(omitted_paths)}) — inspect locally]: "
            shown: list[str] = []
            cur_len = len(prefix)
            for idx, rel in enumerate(omitted_paths):
                safe_rel = _sanitize_text(rel, 120, scrub_roots=scrub_roots)
                rem_after = len(omitted_paths) - idx - 1
                suffix_reserve = len(f", (+{rem_after} more)") if rem_after > 0 else 0
                sep = ", " if shown else ""
                if cur_len + len(sep) + len(safe_rel) + suffix_reserve <= footer_budget:
                    shown.append(safe_rel)
                    cur_len += len(sep) + len(safe_rel)
                else:
                    leftover = len(omitted_paths) - idx
                    tail = f", (+{leftover} more)" if shown else f"(+{leftover} files)"
                    if cur_len + len(tail) <= footer_budget:
                        shown.append(tail.lstrip(", "))
                    break
            footer_text = (prefix + ", ".join(shown))[:footer_budget]

    parts = [p for p in (previews_text, markers_text, footer_text) if p]
    result = "\n".join(parts)
    if len(result) > budget and previews_text:
        # Trim previews ONLY — never chop priority markers or omitted-files footer
        non_preview = "\n".join(p for p in (markers_text, footer_text) if p)
        avail = max(0, budget - len(non_preview) - (1 if non_preview else 0))
        trimmed_previews = _sanitize_text(previews_text, avail, scrub_roots=scrub_roots) if avail >= 24 else ""
        result = "\n".join(p for p in (trimmed_previews, non_preview) if p)
    return result[:budget]


def _collect_worktree_diff_for_advisor(
    handle: WorktreeHandle,
    max_chars: int = _MAX_DIFF_CHARS,
    *,
    exclusive_paths: list[str] | None = None,
    scrub_roots: tuple[Path, ...] = (),
) -> str:
    wt = handle.worktree_dir
    base = handle.effective_base or handle.base_commit or "HEAD"
    mount_exact = {
        _strip_dot_slash(m.replace("\\", "/")).rstrip("/").casefold()
        for m in handle.linked_mounts if m and _strip_dot_slash(m.replace("\\", "/")).rstrip("/")
    }
    mount_prefixes = tuple(m + "/" for m in mount_exact if m)

    # First enumerate tracked changed paths and strictly filter sensitive filenames & out-of-scope files BEFORE diffing
    names_proc = _run_git(wt, "-c", "core.quotepath=false", "diff", "--name-only", "-z", base, check=False, timeout=5.0)
    allowed_files: list[str] = []
    if names_proc.returncode == 0 and names_proc.stdout:
        for raw in names_proc.stdout.split("\0"):
            rel = _strip_dot_slash(raw.replace("\\", "/")).strip()
            if not rel:
                continue
            low = rel.casefold()
            if low == ".git" or low.startswith(".git/") or low == ".teamup" or low.startswith(".teamup/"):
                continue
            if low in mount_exact or (mount_prefixes and low.startswith(mount_prefixes)):
                continue
            if _is_sensitive_filename(rel):
                continue
            if exclusive_paths is not None and not _path_within_allowed(rel, exclusive_paths):
                continue
            allowed_files.append(rel)

    # Enumerate approved untracked new files
    untracked_files_all: list[str] = []
    untracked_proc = _run_git(
        wt, "-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard", "-z",
        check=False, timeout=5.0,
    )
    if untracked_proc.returncode == 0 and untracked_proc.stdout:
        for raw in untracked_proc.stdout.split("\0"):
            rel = _strip_dot_slash(raw.replace("\\", "/")).strip()
            if not rel:
                continue
            low = rel.casefold()
            if low == ".git" or low.startswith(".git/") or low == ".teamup" or low.startswith(".teamup/"):
                continue
            if low in mount_exact or (mount_prefixes and low.startswith(mount_prefixes)):
                continue
            if _is_sensitive_filename(rel):
                continue
            if exclusive_paths is not None and not _path_within_allowed(rel, exclusive_paths):
                continue
            if _resolve_worktree_rel_path(wt, rel, linked_mounts=handle.linked_mounts) is None:
                continue
            untracked_files_all.append(rel)

    if not allowed_files and not untracked_files_all:
        return ""

    _MAX_BLOB_INSPECT_BYTES = 256 * 1024
    _MAX_TRACKED_FILES = 16
    _MAX_UNTRACKED_FILES = 16

    # 1. Inspect approved untracked new files FIRST so any unused untracked slack flows into tracked budget
    untracked_previews: list[tuple[str, str]] = []
    untracked_markers: list[tuple[str, str]] = []
    for rel in untracked_files_all[:_MAX_UNTRACKED_FILES]:
        resolved = _resolve_worktree_rel_path(wt, rel, linked_mounts=handle.linked_mounts)
        if resolved is None:
            continue
        _, full = resolved
        try:
            f_size = full.stat().st_size
            if f_size > _MAX_BLOB_INSPECT_BYTES:
                marker = f"--- /dev/null\n+++ b/{rel}\n# [omitted: new file exceeds {_MAX_BLOB_INSPECT_BYTES // 1024} KiB inspection limit]"
                untracked_markers.append((rel, marker))
                continue
            with full.open("rb") as fh:
                raw_b = fh.read(_MAX_BLOB_INSPECT_BYTES + 1)
            if len(raw_b) > _MAX_BLOB_INSPECT_BYTES:
                marker = f"--- /dev/null\n+++ b/{rel}\n# [omitted: new file exceeds {_MAX_BLOB_INSPECT_BYTES // 1024} KiB inspection limit]"
                untracked_markers.append((rel, marker))
                continue
            if b"\x00" in raw_b[:4096]:
                continue
            redacted_body, ambiguous = _redact_full_text_checked(
                raw_b.decode("utf-8", errors="replace"),
                suffix=Path(rel).suffix.casefold(),
            )
            if ambiguous:
                omitted = f"--- /dev/null\n+++ b/{rel}\n# [omitted: ambiguous redaction boundary]"
                untracked_markers.append((rel, omitted))
                continue
        except OSError:
            continue
        clipped = redacted_body[:4000]
        prefixed = "\n".join("+" + ln for ln in clipped.splitlines())
        if len(redacted_body) > 4000:
            prefixed += "\n# [truncated]"
        block = f"--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1 @@\n{prefixed}"
        untracked_previews.append((rel, block))
    extra_untracked = untracked_files_all[_MAX_UNTRACKED_FILES:]

    untracked_cap = max_chars if not allowed_files else max(1500, int(max_chars * 0.30))
    untracked_section = _assemble_budgeted_diff_section(
        untracked_previews,
        untracked_markers,
        extra_untracked,
        untracked_cap,
        scrub_roots=scrub_roots,
        section_kind="untracked",
    )

    # 2. Inspect tracked files using bounded pre-read size gate + document-redacted unified diffs
    tracked_previews: list[tuple[str, str]] = []
    tracked_markers: list[tuple[str, str]] = []
    for rel in allowed_files[:_MAX_TRACKED_FILES]:
        suffix = Path(rel).suffix.casefold()
        before_bytes = b""
        before_oversized = False
        size_proc = _run_git(wt, "cat-file", "-s", f"{base}:{rel}", check=False, timeout=5.0)
        if size_proc.returncode == 0 and (size_proc.stdout or "").strip().isdigit():
            blob_size = int(size_proc.stdout.strip())
            if blob_size > _MAX_BLOB_INSPECT_BYTES:
                before_oversized = True
            else:
                show_proc = _run_git_bytes(wt, "show", f"{base}:{rel}", check=False, timeout=5.0)
                if show_proc.returncode == 0 and show_proc.stdout:
                    before_bytes = show_proc.stdout

        after_bytes = b""
        after_oversized = False
        resolved_after = _resolve_worktree_rel_path(wt, rel, linked_mounts=handle.linked_mounts)
        if resolved_after is not None:
            _, full_after = resolved_after
            try:
                if full_after.stat().st_size > _MAX_BLOB_INSPECT_BYTES:
                    after_oversized = True
                else:
                    with full_after.open("rb") as fh:
                        after_bytes = fh.read(_MAX_BLOB_INSPECT_BYTES + 1)
                    if len(after_bytes) > _MAX_BLOB_INSPECT_BYTES:
                        after_oversized = True
                        after_bytes = b""
            except OSError:
                continue

        if before_oversized or after_oversized:
            marker = f"--- a/{rel}\n+++ b/{rel}\n# [omitted: file exceeds {_MAX_BLOB_INSPECT_BYTES // 1024} KiB inspection limit; inspect locally]"
            tracked_markers.append((rel, marker))
            continue
        if b"\x00" in before_bytes[:4096] or b"\x00" in after_bytes[:4096]:
            continue
        before_redacted, before_amb = _redact_full_text_checked(before_bytes.decode("utf-8", errors="replace"), suffix=suffix)
        after_redacted, after_amb = _redact_full_text_checked(after_bytes.decode("utf-8", errors="replace"), suffix=suffix)
        if before_amb or after_amb:
            omitted = f"--- a/{rel}\n+++ b/{rel}\n# [omitted: ambiguous redaction boundary]"
            tracked_markers.append((rel, omitted))
            continue
        b_lines = before_redacted.splitlines()
        a_lines = after_redacted.splitlines()
        patch_lines = list(unified_diff(b_lines, a_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}", n=3, lineterm=""))
        if patch_lines:
            tracked_previews.append((rel, "\n".join(patch_lines)))
        else:
            note = f"--- a/{rel}\n+++ b/{rel}\n# [omitted: changed lines fully redacted or whitespace-only]"
            tracked_markers.append((rel, note))
    extra_tracked = allowed_files[_MAX_TRACKED_FILES:]

    tracked_budget = max_chars - (len(untracked_section) + 1 if untracked_section else 0)
    tracked_section = _assemble_budgeted_diff_section(
        tracked_previews,
        tracked_markers,
        extra_tracked,
        tracked_budget,
        scrub_roots=scrub_roots,
        section_kind="tracked",
    )

    if tracked_section and untracked_section:
        return f"{tracked_section}\n{untracked_section}"
    return tracked_section or untracked_section


def _read_safe_repo_map(worktree_dir: Path) -> str:
    wt_resolved = worktree_dir.resolve()
    teamup_dir = wt_resolved / ".teamup"
    rm_path = teamup_dir / "repo-map.md"
    try:
        if not os.path.lexists(teamup_dir) or _is_link_or_reparse(teamup_dir) or not teamup_dir.is_dir():
            return ""
        if not os.path.lexists(rm_path) or _is_link_or_reparse(rm_path):
            return ""
        resolved = rm_path.resolve(strict=True)
        resolved.relative_to(wt_resolved)
        if not resolved.is_file() or resolved.stat().st_nlink != 1:
            return ""
        with resolved.open("rb") as fh:
            raw = fh.read(32 * 1024)
        if b"\x00" in raw[:4096]:
            return ""
        return raw.decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return ""


def _sanitize_handoff_mapping(handoff: Any, *, scrub_roots: tuple[Path, ...] = ()) -> Any:
    if isinstance(handoff, Mapping):
        return {
            str(k): _sanitize_handoff_mapping(v, scrub_roots=scrub_roots)
            for k, v in handoff.items()
        }
    if isinstance(handoff, (list, tuple)):
        return [_sanitize_handoff_mapping(v, scrub_roots=scrub_roots) for v in handoff[:64]]
    if isinstance(handoff, str):
        return _sanitize_text(handoff, 20_000, scrub_roots=scrub_roots)
    return handoff


def build_advisor_brief(
    *,
    job: dict[str, Any],
    handle: WorktreeHandle,
    verify_failure: dict[str, Any] | None,
    repo_map_text: str = "",
) -> str:
    """Assemble bounded, path-scrubbed, secret-redacted diagnostic markdown for the read-only advisor."""
    scrub_roots = (handle.worktree_dir, handle.repo_path)
    fail = verify_failure or {}
    check_name = _sanitize_text(str(fail.get("checkName") or "verify"), 100, scrub_roots=scrub_roots)
    exit_code = fail.get("exitCode")
    raw_preview = str(fail.get("outputPreview") or "")
    full_preview = _sanitize_full_text(raw_preview, scrub_roots=scrub_roots)
    task_ref_safe = _sanitize_text(str(job.get("taskRef") or ""), 80, scrub_roots=scrub_roots)
    verify_ref = f"teamup task inspect --task {task_ref_safe} --full" if task_ref_safe else "完整验收输出"
    verify_block = render_bounded_block(
        full_preview,
        max_chars=_MAX_VERIFY_CHARS,
        full_ref=verify_ref,
        header="首行结论",
    )
    diff_txt = _collect_worktree_diff_for_advisor(
        handle,
        _MAX_DIFF_CHARS,
        exclusive_paths=job.get("paths"),
        scrub_roots=scrub_roots,
    )
    slices = extract_stack_file_slices(
        handle.worktree_dir,
        raw_preview,
        linked_mounts=handle.linked_mounts,
    )

    raw_rm = repo_map_text or _read_safe_repo_map(handle.worktree_dir)
    repo_map_txt = _sanitize_text(raw_rm, _MAX_REPO_MAP_CHARS, scrub_roots=scrub_roots) if raw_rm else ""

    approved = "\n".join(f"- {p}" for p in (job.get("paths") or []))
    parts = [
        "# Team Up Read-Only Advisor Diagnostic Brief",
        f"- Task: {_sanitize_text(str(job.get('taskRef') or ''), 48)} / Card: {_sanitize_text(str(job.get('cardId') or ''), 64)}",
        f"- Title: {_sanitize_text(str(job.get('cardTitle') or ''), 160, scrub_roots=scrub_roots)}",
        f"- Failing Worker Role: {_sanitize_text(str(job.get('role') or ''), 32)} (Stage 1 warm self-rework failed)",
        f"## Approved Write Paths\n{approved}",
        f"## Card Goal\n{_sanitize_text(str(job.get('cardSummary') or ''), 1500, scrub_roots=scrub_roots)}",
        f"## Verification Failure\n- Check: `{check_name}` (exitCode={exit_code})\n{verify_block}",
    ]
    handoff_candidate = None
    for source in (job, fail):
        if isinstance(source, Mapping):
            for key in ("handoffContext", "handoff", "priorHandoff", "warmHandoff"):
                val = source.get(key)
                if isinstance(val, Mapping) and val:
                    handoff_candidate = val
                    break
        if handoff_candidate is not None:
            break
    if handoff_candidate is not None:
        safe_handoff = _sanitize_handoff_mapping(handoff_candidate, scrub_roots=scrub_roots)
        handoff_block = summarize_handoff_context(safe_handoff, max_chars=1200)
        if handoff_block:
            parts.append(f"## Cross-End Handoff Context\n{handoff_block}")
    if diff_txt:
        parts.append(f"## Current Worktree Unified Diff (Redacted)\n```diff\n{diff_txt}\n```")
    if slices:
        slice_blocks = [f"### {rel}\n```\n{_scrub_host_paths(code, scrub_roots)}\n```" for rel, code in slices]
        parts.append("## Referenced Source Slices\n" + "\n\n".join(slice_blocks))
    if repo_map_txt:
        parts.append(f"## Repository Map\n```\n{repo_map_txt}\n```")
    return "\n\n".join(parts) + "\n"


def build_advisor_prompt(brief_filename: str = "advisor-brief.md") -> str:
    return (
        "你是 Team Up 只读技术顾问（Diagnostic Advisor）。\n"
        f"请只读查看当前目录中的 `{brief_filename}`，定位验收失败的根本原因，并给出最小精确修复方案。\n"
        "硬性约束：\n"
        "1. 严格只读：禁止修改或创建任何文件，禁止访问当前目录之外的任何路径。\n"
        "2. 只输出一个合法 JSON 对象（不要输出额外说明文字），严格遵循 Schema：\n"
        '{"verdict":"patch_plan","rootCause":"1-2句根因定位","steps":[{"file":"相对路径","change":"精确修改要点"}],"verifyHint":"需重点复核的验证点"}\n'
        "3. 如果根因超出了现有代码微修能力（例如需要重写整体架构或原端明显陷入死循环），返回：\n"
        '{"verdict":"escalate_execution","rootCause":"为什么应直接换端重做","steps":[],"verifyHint":""}\n'
        "4. 总输出保持精炼（<=600 tokens），steps 最多 8 条且每条 file 必须位于批准修改路径内。"
    )


def build_advisor_argv(
    cli: HostCliInfo,
    *,
    temp_dir: Path,
    prompt: str,
    timeout_seconds: int = 60,
) -> list[str]:
    del timeout_seconds
    role = cli.role
    exe = cli.exe
    if not exe:
        raise ValueError(f"advisor_exe_missing:{role}")
    td = str(temp_dir)
    if role == "codex":
        argv = [
            exe, "exec", "--json", "-s", "read-only", "--ephemeral", "--skip-git-repo-check",
            "-c", 'windows.sandbox="mxc"',
            "-c", 'approval_policy="never"',
            "-c", "notify=[]",
            "-C", td, prompt,
        ]
    elif role == "antigravity":
        argv = [
            exe, "--print", prompt,
            "--mode", "plan", "--sandbox",
            "--disable-slash-commands",
            "--output-format", "stream-json",
            "--add-dir", td,
        ]
    else:
        raise ValueError(f"unsupported_advisor_role: {role}")

    if os.name == "nt" and len(subprocess.list2cmdline(argv)) > 30_000:
        raise ValueError("advisor_cmdline_too_long")
    return argv


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """Require ONE complete verdict JSON document (bare or whole-document fenced ```json ... ```).

    Natural-language prose quoting an illustrative JSON snippet is intentionally rejected.
    """
    text = str(raw_text or "").strip()
    if not text:
        return None
    # 1. Whole document is a single JSON object
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict) and "verdict" in obj:
                return obj
        except ValueError:
            return None
    # 2. Whole document is a single fenced ```json ... ``` block (nothing outside except whitespace)
    m = _FENCED_JSON_RE.fullmatch(text)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict) and "verdict" in obj:
                return obj
        except ValueError:
            return None
    return None


def _validate_step_file(raw_file: str, exclusive_paths: list[str] | None) -> tuple[bool, str]:
    """Validate advisor step `file` path; returns (allowed, clean_posix_path)."""
    s = str(raw_file or "").strip().replace("\\", "/")
    if not s:
        return True, ""
    if "\x00" in s:
        return False, ""
    p = Path(s)
    if p.is_absolute() or p.drive or p.root or ".." in p.parts:
        return False, ""
    norm = normalize_exclusive_path(s)
    if not norm or norm == "*":
        return False, ""
    if exclusive_paths is not None and not _path_within_allowed(norm, exclusive_paths):
        return False, ""
    return True, _sanitize_text(norm, 160)


def parse_advisor_verdict(
    raw_text: str,
    *,
    exclusive_paths: list[str] | None = None,
) -> AdvisorVerdict | None:
    """Strictly validate advisor JSON output and enforce `exclusive_paths` scope on every step."""
    obj = _extract_json_object(raw_text)
    if not isinstance(obj, dict):
        return None
    verdict = str(obj.get("verdict") or "").strip().lower()
    if verdict not in ("patch_plan", "escalate_execution"):
        return None
    root_cause = _sanitize_text(str(obj.get("rootCause") or obj.get("root_cause") or ""), 400)
    verify_hint = _sanitize_text(str(obj.get("verifyHint") or obj.get("verify_hint") or ""), 300)
    raw_steps = obj.get("steps")
    steps: list[dict[str, str]] = []
    if isinstance(raw_steps, list):
        for item in raw_steps[:_MAX_STEPS]:
            if not isinstance(item, dict):
                continue
            change = _sanitize_text(str(item.get("change") or ""), 320)
            if not change:
                continue
            ok_file, clean_file = _validate_step_file(str(item.get("file") or ""), exclusive_paths)
            if not ok_file:
                # Drop out-of-scope or traversal step completely rather than preserving untrusted instructions
                continue
            steps.append({"file": clean_file, "change": change})
    if verdict == "patch_plan":
        if not root_cause or not steps:
            return None
    return AdvisorVerdict(
        verdict=verdict,
        root_cause=root_cause,
        steps=steps,
        verify_hint=verify_hint,
    )


def format_advisor_plan(verdict: AdvisorVerdict, *, advisor_role: str) -> str:
    """Format a bounded (<=2000 chars), redacted `[ADVISOR_TECHNICAL_PLAN]` block."""
    root_cause_safe = _sanitize_text(verdict.root_cause, 400)
    plan_conclusion = extract_first_line_conclusion(root_cause_safe or "未能定位根因")
    lines = [
        f"[ADVISOR_TECHNICAL_PLAN] (只读技术顾问 {advisor_role} 诊断；仅在批准路径内执行修复)",
        f"[首行结论] {plan_conclusion}" if plan_conclusion else "[首行结论]",
        f"根因定位: {verdict.root_cause}",
        "精确修改步骤:",
    ]
    for i, st in enumerate(verdict.steps[:_MAX_STEPS], 1):
        prefix = f"{st['file']}: " if st.get("file") else ""
        lines.append(f"{i}. {prefix}{st['change']}")
    if verdict.verify_hint:
        lines.append(f"重点验证: {verdict.verify_hint}")
    return _sanitize_text("\n".join(lines), _MAX_PLAN_CHARS)


def _cleanup_temp_dir(path: Path) -> None:
    safe_remove_tree_no_follow(path)


def run_advisor_consult(
    cli: HostCliInfo,
    *,
    job: dict[str, Any],
    handle: WorktreeHandle,
    verify_failure: dict[str, Any] | None,
    repo_map_text: str = "",
    timeout_seconds: int = 60,
    cancel_check: Callable[[], bool] | None = None,
    contract_verifier: Callable[[HostCliInfo], tuple[bool, str]] | None = None,
) -> AdvisorOutcome:
    """Run one bounded, handle-bound read-only advisor diagnostic turn in an isolated temp dir."""
    started = time.monotonic()
    if contract_verifier is not None:
        ok_contract, fail_reason = contract_verifier(cli)
        if not ok_contract:
            return AdvisorOutcome(
                ok=False,
                advisor_role=cli.role if cli else "",
                verdict="fallback_escalate",
                reason_code=fail_reason,
            )

    temp_dir: Path | None = None
    try:
        temp_dir = Path(tempfile.mkdtemp(prefix="teamup-advisor-"))
        brief = build_advisor_brief(
            job=job,
            handle=handle,
            verify_failure=verify_failure,
            repo_map_text=repo_map_text,
        )
        brief_path = temp_dir / "advisor-brief.md"
        brief_path.write_text(brief, encoding="utf-8")
        try:
            os.chmod(brief_path, stat.S_IREAD)
        except OSError:
            pass

        prompt = build_advisor_prompt("advisor-brief.md")
        env = _child_env(cli.role, cli_info=cli)

        # Terminal-event 5s early-stop with incremental UTF-8 decoder so split multibyte chars never corrupt JSONL
        early_done_at: list[float | None] = [None]
        early_stop_requested = {"done": False}
        partial_line = [""]
        utf8_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")

        def _on_output(label: str, chunk: bytes) -> None:
            if label != "stdout" or early_done_at[0] is not None:
                return
            text = partial_line[0] + utf8_dec.decode(chunk, final=False)
            lines = text.split("\n")
            partial_line[0] = lines.pop()[-131072:]
            for ln in lines:
                s = ln.strip()
                if not s.startswith("{"):
                    continue
                try:
                    ev = json.loads(s)
                except ValueError:
                    continue
                if isinstance(ev, dict) and _is_terminal_worker_event(cli.role, ev):
                    early_done_at[0] = time.monotonic()
                    return

        def _cancelled() -> bool:
            if cancel_check and cancel_check():
                return True
            done_at = early_done_at[0]
            if done_at is not None and time.monotonic() - done_at >= 5.0:
                early_stop_requested["done"] = True
                return True
            return False

        # Keep the verified non-share-write/delete handle open continuously across contract check & subprocess creation!
        if contract_verifier is None:
            with _hold_verified_advisor_exe(cli) as (held, fail_reason):
                if held is None:
                    return AdvisorOutcome(
                        ok=False,
                        advisor_role=cli.role if cli else "",
                        verdict="fallback_escalate",
                        reason_code=fail_reason,
                    )
                ok_att, att_reason = _attest_held_identity(cli.role, held, use_cache=True)
                if not ok_att:
                    return AdvisorOutcome(
                        ok=False,
                        advisor_role=cli.role,
                        verdict="fallback_escalate",
                        reason_code=att_reason,
                    )
                pinned_cli = HostCliInfo(
                    role=cli.role, configured=True, exe=str(held["path"]),
                    version=cli.version, status=cli.status, reason=cli.reason, extra=dict(cli.extra),
                )
                argv = build_advisor_argv(pinned_cli, temp_dir=temp_dir, prompt=prompt, timeout_seconds=timeout_seconds)
                res = run_headless_process(
                    argv,
                    temp_dir,
                    timeout=max(15, int(timeout_seconds)),
                    stall_timeout=max(15, int(timeout_seconds)),
                    no_fs_change_timeout=None,
                    output_limit=4 * 1024 * 1024,
                    env=env,
                    use_default_desktop=(cli.role == "codex"),
                    ignore_stderr_activity=True,
                    on_output=_on_output,
                    cancelled=_cancelled,
                )
        else:
            argv = build_advisor_argv(cli, temp_dir=temp_dir, prompt=prompt, timeout_seconds=timeout_seconds)
            res = run_headless_process(
                argv,
                temp_dir,
                timeout=max(15, int(timeout_seconds)),
                stall_timeout=max(15, int(timeout_seconds)),
                no_fs_change_timeout=None,
                output_limit=4 * 1024 * 1024,
                env=env,
                use_default_desktop=(cli.role == "codex"),
                ignore_stderr_activity=True,
                on_output=_on_output,
                cancelled=_cancelled,
            )
        early_stopped = res.status == "cancelled" and early_stop_requested["done"]
        status = "exited" if early_stopped else res.status
        exit_code = 0 if early_stopped else res.exit_code
        elapsed = round(time.monotonic() - started, 1)

        if status == "cancelled":
            return AdvisorOutcome(
                ok=False, advisor_role=cli.role, verdict="fallback_escalate",
                reason_code="task_cancelled", duration_sec=elapsed,
            )
        if status in ("timeout", "timed_out", "stalled"):
            return AdvisorOutcome(
                ok=False, advisor_role=cli.role, verdict="fallback_escalate",
                reason_code="advisor_timeout", duration_sec=elapsed,
            )
        if status != "exited" or (exit_code or 0) != 0:
            return AdvisorOutcome(
                ok=False, advisor_role=cli.role, verdict="fallback_escalate",
                reason_code=f"advisor_exit_{exit_code}", duration_sec=elapsed,
            )

        stdout_bytes = res.stdout or b""
        parsed_ok, _, _, raw_summary = parse_worker_output(cli.role, stdout_bytes)
        # Never scan raw JSONL tool outputs; require verified final assistant summary
        if not parsed_ok or not (raw_summary or "").strip():
            return AdvisorOutcome(
                ok=False, advisor_role=cli.role, verdict="fallback_escalate",
                reason_code="advisor_no_final_summary", duration_sec=elapsed,
            )
        parsed = parse_advisor_verdict(raw_summary, exclusive_paths=job.get("paths"))
        if parsed is None:
            return AdvisorOutcome(
                ok=False, advisor_role=cli.role, verdict="fallback_escalate",
                reason_code="advisor_malformed_json", duration_sec=elapsed,
                raw_summary=_sanitize_text(raw_summary, 400),
            )
        if parsed.verdict == "escalate_execution":
            return AdvisorOutcome(
                ok=True, advisor_role=cli.role, verdict="escalate_execution",
                reason_code="advisor_escalated", duration_sec=elapsed,
                root_cause=parsed.root_cause,
            )
        plan_text = format_advisor_plan(parsed, advisor_role=cli.role)
        return AdvisorOutcome(
            ok=True, advisor_role=cli.role, verdict="patch_plan",
            reason_code="advisor_patch_plan", duration_sec=elapsed,
            plan_text=plan_text, root_cause=parsed.root_cause,
        )
    except Exception as exc:
        return AdvisorOutcome(
            ok=False,
            advisor_role=cli.role,
            verdict="fallback_escalate",
            reason_code="advisor_error",
            duration_sec=round(time.monotonic() - started, 1),
            raw_summary=_sanitize_text(str(exc), 200),
        )
    finally:
        if temp_dir is not None:
            _cleanup_temp_dir(temp_dir)
