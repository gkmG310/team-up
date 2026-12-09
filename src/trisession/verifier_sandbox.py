"""Capability-free AppContainer identity for native verification children."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes as win
from dataclasses import dataclass
from pathlib import Path
import re


@dataclass(frozen=True)
class AppContainer:
    pointer: int
    sid: str

    def require_child_token(self, process_handle: int) -> None:
        """Probe the suspended child's actual kernel token before executing code."""
        from .admin_auth import _ADVAPI32, _K32, _query_token_info, _sid_to_string

        token = ctypes.c_void_p()
        if not _ADVAPI32.OpenProcessToken(process_handle, 0x0008, ctypes.byref(token)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            app, app_size = _query_token_info(token, 29)  # TokenIsAppContainer
            sid, sid_size = _query_token_info(token, 31)  # TokenAppContainerSid
            caps, caps_size = _query_token_info(token, 30)  # TokenCapabilities
            if (app is None or app_size < ctypes.sizeof(win.DWORD) or win.DWORD.from_buffer(app).value != 1
                    or sid is None or sid_size < ctypes.sizeof(ctypes.c_void_p)
                    or _sid_to_string(ctypes.c_void_p.from_buffer(sid)) != self.sid
                    or caps is None or caps_size < ctypes.sizeof(win.DWORD) or win.DWORD.from_buffer(caps).value != 0):
                raise PermissionError("verifier_child_isolation_unverified")
        finally:
            _K32.CloseHandle(token)


def _userenv():
    library = ctypes.WinDLL("userenv", use_last_error=True)
    sid_ptr = ctypes.POINTER(ctypes.c_void_p)
    library.CreateAppContainerProfile.restype = ctypes.c_long
    library.CreateAppContainerProfile.argtypes = [win.LPCWSTR, win.LPCWSTR, win.LPCWSTR, ctypes.c_void_p,
                                                  win.DWORD, sid_ptr]
    library.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
    library.DeriveAppContainerSidFromAppContainerName.argtypes = [win.LPCWSTR, sid_ptr]
    library.DeleteAppContainerProfile.argtypes = [win.LPCWSTR]
    library.DeleteAppContainerProfile.restype = ctypes.c_long
    return library


@contextmanager
def appcontainer_profile(name: str, *, provision: bool, disposable: bool = False):
    """Use a deployment-scoped SID. Only the low-privilege worker provisions its profile."""
    from .admin_auth import _sid_to_string

    if not re.fullmatch(r"TeamUpVerify[.][a-z0-9]{8,32}", name):
        raise ValueError("invalid verifier AppContainer name")
    lib = _userenv()
    free = ctypes.WinDLL("advapi32", use_last_error=True).FreeSid
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    pointer = ctypes.c_void_p()
    owned = False
    if provision:
        result = lib.CreateAppContainerProfile(name, name, "Team up native verifier", None, 0, ctypes.byref(pointer))
        if result & 0xFFFFFFFF != 0x800700B7 and result != 0:
            raise OSError(f"verifier AppContainer profile unavailable: {result & 0xFFFFFFFF:#x}")
        owned = result == 0
        if disposable and not owned:
            raise PermissionError("verifier_profile_already_exists")
    if not pointer.value:
        status = lib.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(pointer))
        if status != 0 or not pointer.value:
            raise OSError("verifier AppContainer SID unavailable")
    try:
        sid = _sid_to_string(pointer)
        if not sid or not sid.startswith("S-1-15-2-"):
            raise PermissionError("verifier AppContainer SID invalid")
        box = AppContainer(pointer.value, sid)
        if provision:
            with session0_desktop_access(box):
                yield box
        else:
            yield box
    finally:
        free(pointer)
        if disposable and owned:
            if lib.DeleteAppContainerProfile(name) != 0:
                raise OSError("verifier_profile_cleanup_unverified")


def lease_profile_name(run_id: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{64}", run_id):
        raise ValueError("invalid verifier run identity")
    return "TeamUpVerify." + run_id[:32]


def lease_job_name(run_id: str) -> str:
    return "Local" + chr(92) + lease_profile_name(run_id)


def reap_lease_profile(run_id: str) -> bool:
    from .headless_job import job_has_exited

    if not job_has_exited(lease_job_name(run_id)):
        return False
    result = _userenv().DeleteAppContainerProfile(lease_profile_name(run_id)) & 0xFFFFFFFF
    return result in (0, 0x80070002, 0x80070490)


def lease_package_sid(run_id: str) -> str:
    with appcontainer_profile(lease_profile_name(run_id), provision=False) as box:
        return box.sid


def profile_path(appcontainer: AppContainer) -> Path:
    lib = _userenv()
    lib.GetAppContainerFolderPath.argtypes = [win.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    lib.GetAppContainerFolderPath.restype = ctypes.c_long
    pointer = ctypes.c_void_p()
    if lib.GetAppContainerFolderPath(appcontainer.sid, ctypes.byref(pointer)) != 0 or not pointer.value:
        raise OSError("verifier AppContainer profile folder unavailable")
    try:
        return Path(ctypes.wstring_at(pointer))
    finally:
        release = ctypes.WinDLL("ole32").CoTaskMemFree
        release.argtypes = [ctypes.c_void_p]
        release.restype = None
        release(pointer)


def verification_temp(box: AppContainer) -> Path:
    folder = profile_path(box)
    if (not folder.is_absolute() or folder.name.casefold() != "ac"
            or folder.parents[1].name.casefold() != "packages"):
        raise PermissionError("verifier_profile_path_unverified")
    temp = folder / "Temp"
    temp.mkdir(exist_ok=True)
    if temp.is_symlink() or bool(getattr(temp.lstat(), "st_file_attributes", 0) & 0x400):
        raise PermissionError("verifier_profile_path_unverified")
    return temp


def verification_environment(box: AppContainer, system_root: Path) -> dict[str, str]:
    # Windows uses the original LocalAppData root to construct the child's
    # redirected AppContainer LocalAppData and Temp paths. Argv does not get
    # this environment redirection and uses verification_temp directly.
    local = verification_temp(box).parents[3]
    return {
        "SystemRoot": str(system_root), "WINDIR": str(system_root),
        "PATH": str(system_root / "System32"),
        "LOCALAPPDATA": str(local), "TEMP": str(local / "Temp"), "TMP": str(local / "Temp"),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
        "PYTEST_ADDOPTS": "-p no:xonsh -p no:cacheprovider",
        "NPM_CONFIG_CACHE": str(local / "Temp" / "npm-cache"), "NODE_DISABLE_COMPILE_CACHE": "1",
    }


_VERIFY_PYTHON_BOOTSTRAP = """
import json
import os
import runpy
import stat
import sys
from pathlib import Path
raw_root, paths, bindings_json, operation, target, *args = sys.argv[1:]
root = Path(raw_root)
bindings = [(Path(m_rel), Path(m_dst).resolve(strict=True)) for m_rel, m_dst in json.loads(bindings_json)]
def checked(raw, directory, *, allow_mirror=False):
    path = Path(raw)
    cursor = root
    matched_mirror = None
    for part in path.relative_to(root).parts:
        cursor /= part
        info = cursor.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            if not allow_mirror:
                raise PermissionError("verify_python_path_changed")
            resolved_cursor = cursor.resolve(strict=True)
            for m_path, m_dst in bindings:
                if cursor == m_path and resolved_cursor == m_dst:
                    matched_mirror = m_dst
                    break
            if matched_mirror is None:
                raise PermissionError("verify_python_path_changed")
            break
    resolved = path.resolve(strict=True)
    if matched_mirror is not None:
        if (resolved != matched_mirror and not resolved.is_relative_to(matched_mirror)) or resolved.is_dir() != directory:
            raise PermissionError("verify_python_path_changed")
    elif not resolved.is_relative_to(root) or resolved.is_dir() != directory:
        raise PermissionError("verify_python_path_changed")
    return str(resolved) if matched_mirror is not None else raw
checked_paths = [checked(path, True, allow_mirror=True) for path in json.loads(paths)]
root_entry = checked(raw_root, True, allow_mirror=False)
if root_entry not in checked_paths:
    checked_paths.append(root_entry)
sys.path[:0] = checked_paths
if operation != "-m":
    checked(target, False, allow_mirror=False)
sys.argv = [target, *args]
if operation == "-m":
    runpy.run_module(target, run_name="__main__", alter_sys=True)
else:
    runpy.run_path(target, run_name="__main__")
"""


import threading as _threading

_DESKTOP_ACL_LOCK = _threading.Lock()
# handle_int -> {"baseline_dacl": c_void_p, "baseline_sd": c_void_p, "grants": {sid_str: (sid_ptr, mask)}}
_ACTIVE_DESKTOP_GRANTS: dict[int, dict] = {}


class _WinTrustee(ctypes.Structure):
    _fields_ = [
        ("pMultipleTrustee", ctypes.c_void_p),
        ("MultipleTrusteeOperation", win.DWORD),
        ("TrusteeForm", win.DWORD),
        ("TrusteeType", win.DWORD),
        ("ptstrName", ctypes.c_void_p),
    ]


class _WinExplicitAccess(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", win.DWORD),
        ("grfAccessMode", win.DWORD),
        ("grfInheritance", win.DWORD),
        ("Trustee", _WinTrustee),
    ]


def _win_acl_apis():
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.GetSecurityInfo.argtypes = [
        win.HANDLE, win.DWORD, win.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    adv.GetSecurityInfo.restype = win.DWORD
    adv.SetEntriesInAclW.argtypes = [
        win.ULONG, ctypes.POINTER(_WinExplicitAccess), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    adv.SetEntriesInAclW.restype = win.DWORD
    adv.SetSecurityInfo.argtypes = [
        win.HANDLE, win.DWORD, win.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    adv.SetSecurityInfo.restype = win.DWORD
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.LocalFree.restype = ctypes.c_void_p
    return adv, k32


def _rebuild_window_object_dacl_locked(handle: int) -> bool:
    adv, k32 = _win_acl_apis()
    state = _ACTIVE_DESKTOP_GRANTS.get(handle)
    if state is None:
        return False
    grants = list(state["grants"].values())
    if not grants:
        rc = adv.SetSecurityInfo(win.HANDLE(handle), 7, 4, None, None, state["baseline_dacl"], None)
        return rc == 0
    arr = (_WinExplicitAccess * len(grants))()
    for idx, (sid_ptr, mask) in enumerate(grants):
        arr[idx].grfAccessPermissions = mask
        arr[idx].grfAccessMode = 1  # GRANT_ACCESS
        arr[idx].grfInheritance = 0  # NO_INHERITANCE
        arr[idx].Trustee.TrusteeForm = 0  # TRUSTEE_IS_SID
        arr[idx].Trustee.TrusteeType = 0  # TRUSTEE_IS_UNKNOWN
        arr[idx].Trustee.ptstrName = sid_ptr
    new_dacl = ctypes.c_void_p()
    rc = adv.SetEntriesInAclW(len(grants), arr, state["baseline_dacl"], ctypes.byref(new_dacl))
    if rc != 0 or not new_dacl.value:
        return False
    try:
        rc = adv.SetSecurityInfo(win.HANDLE(handle), 7, 4, None, None, new_dacl, None)
        return rc == 0
    finally:
        k32.LocalFree(new_dacl)


def _acquire_window_object_ace(handle: int, sid_str: str, sid_ptr: int, access_mask: int) -> bool:
    adv, k32 = _win_acl_apis()
    with _DESKTOP_ACL_LOCK:
        state = _ACTIVE_DESKTOP_GRANTS.get(handle)
        created = False
        if state is None:
            old_dacl = ctypes.c_void_p()
            sd = ctypes.c_void_p()
            rc = adv.GetSecurityInfo(
                win.HANDLE(handle), 7, 4, None, None, ctypes.byref(old_dacl), None, ctypes.byref(sd),
            )
            if rc != 0:
                return False
            state = {"baseline_dacl": old_dacl, "baseline_sd": sd, "grants": {}}
            _ACTIVE_DESKTOP_GRANTS[handle] = state
            created = True
        state["grants"][sid_str] = (sid_ptr, access_mask)
        if not _rebuild_window_object_dacl_locked(handle):
            state["grants"].pop(sid_str, None)
            if created:
                _ACTIVE_DESKTOP_GRANTS.pop(handle, None)
                if state["baseline_sd"].value:
                    k32.LocalFree(state["baseline_sd"])
            return False
        return True


def _release_window_object_ace(handle: int, sid_str: str) -> None:
    _, k32 = _win_acl_apis()
    with _DESKTOP_ACL_LOCK:
        state = _ACTIVE_DESKTOP_GRANTS.get(handle)
        if state is None:
            return
        state["grants"].pop(sid_str, None)
        _rebuild_window_object_dacl_locked(handle)
        if not state["grants"]:
            _ACTIVE_DESKTOP_GRANTS.pop(handle, None)
            if state["baseline_sd"].value:
                k32.LocalFree(state["baseline_sd"])


@contextmanager
def session0_desktop_access(box: AppContainer):
    """Thread-safe, ref-counted Session 0 WindowStation/Desktop ACE grant for USER32-linked binaries (node.exe)."""
    acquired: list[int] = []
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetProcessWindowStation.restype = win.HANDLE
        user32.GetThreadDesktop.argtypes = [win.DWORD]
        user32.GetThreadDesktop.restype = win.HANDLE
        winsta = user32.GetProcessWindowStation()
        desktop = user32.GetThreadDesktop(k32.GetCurrentThreadId())
        # Minimal rights for USER32.dll initialization (no CREATEDESKTOP, EXITWINDOWS, READSCREEN, WRITE_DAC).
        WINSTA_MIN = 0x00020123  # READ_CONTROL | ENUMDESKTOPS | READATTRIBUTES | ACCESSGLOBALATOMS | ENUMERATE
        DESKTOP_MIN = 0x000200C3  # READ_CONTROL | READOBJECTS | CREATEWINDOW | ENUMERATE | WRITEOBJECTS
        if winsta and _acquire_window_object_ace(int(winsta), box.sid, box.pointer, WINSTA_MIN):
            acquired.append(int(winsta))
        if desktop and _acquire_window_object_ace(int(desktop), box.sid, box.pointer, DESKTOP_MIN):
            acquired.append(int(desktop))
    except OSError:
        pass
    try:
        yield
    finally:
        for handle in reversed(acquired):
            try:
                _release_window_object_ace(handle, box.sid)
            except OSError:
                pass


def isolated_python_argv(python: Path, args, python_paths=(), *, root=None, cwd=None, mount_bindings=()):
    if not python_paths:
        return [str(python), "-I", "-B", *args]
    import json
    import re

    from .verify_hooks import VerifyHookError, _validate_contained_path

    if root is None or cwd is None:
        raise VerifyHookError("verify_hook_config_invalid")
    args = list(args)
    while args and args[0] in ("-B", "-I", "-s", "-E"):
        args.pop(0)
    if len(args) >= 2 and args[0] == "-m" and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.]*", args[1]):
        operation, target, *tail = args
    elif args and args[0] and not args[0].startswith("-"):
        target, *tail = args
        target = str(_validate_contained_path(root, cwd / target, expect_dir=False))
        operation = "script"
    else:
        raise VerifyHookError("verify_hook_config_invalid")
    return [str(python), "-I", "-B", "-c", _VERIFY_PYTHON_BOOTSTRAP, str(root),
            json.dumps([str(path) for path in python_paths]),
            json.dumps([[str(m_root), str(m_dst)] for m_root, m_dst in mount_bindings]),
            operation, target, *tail]


def probe_runtime(python: Path, system_root: Path, *, node_deployment: tuple[Path, str] | None = None):
    """Require the installed interpreter, private temp, and configured Node runtime to work before SCM ready."""
    import uuid
    from .headless_job import run_headless_process

    with appcontainer_profile("TeamUpVerify." + uuid.uuid4().hex,
                              provision=True, disposable=True) as box:
        env = verification_environment(box, system_root)
        result = run_headless_process(
            [str(python), "-I", "-B", "-c",
             "import tempfile; tempfile.TemporaryFile().close(); print('verifier-ready')"],
            profile_path(box), timeout=10, output_limit=4096,
            appcontainer=box, env=env,
        )
        if result.status != "exited" or result.exit_code or result.stdout.strip() != b"verifier-ready":
            raise PermissionError("verifier_runtime_probe_failed")
        if node_deployment is not None:
            dep_root, verifier_sid = node_deployment
            if (dep_root / "verifier-config" / "node-pins.json").exists() or (dep_root / "verifier-node").exists():
                from .verifier_node import pinned_toolchain
                with pinned_toolchain(dep_root, verifier_sid) as (node_exe, _bridge):
                    nres = run_headless_process(
                        [str(node_exe), "--version"],
                        profile_path(box), timeout=10, output_limit=4096,
                        appcontainer=box, env=env,
                    )
                    if nres.status != "exited" or nres.exit_code != 0 or not nres.stdout.strip().startswith(b"v"):
                        raise PermissionError(f"verifier_node_runtime_probe_failed:{nres.exit_code}")
