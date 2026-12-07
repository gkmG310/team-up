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
        yield AppContainer(pointer.value, sid)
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
        "NPM_CONFIG_CACHE": str(local / "Temp" / "npm-cache"), "NODE_DISABLE_COMPILE_CACHE": "1",
    }


_VERIFY_PYTHON_BOOTSTRAP = """
import json
import os
import runpy
import stat
import sys
from pathlib import Path
raw_root, paths, operation, target, *args = sys.argv[1:]
root = Path(raw_root)
def checked(raw, directory):
    path = Path(raw)
    cursor = root
    for part in path.relative_to(root).parts:
        cursor /= part
        info = cursor.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PermissionError("verify_python_path_changed")
    if not path.resolve(strict=True).is_relative_to(root) or path.is_dir() != directory:
        raise PermissionError("verify_python_path_changed")
    return raw
sys.path[:0] = [checked(path, True) for path in json.loads(paths)]
if operation != "-m":
    checked(target, False)
sys.argv = [target, *args]
if operation == "-m":
    runpy.run_module(target, run_name="__main__", alter_sys=True)
else:
    runpy.run_path(target, run_name="__main__")
"""


def isolated_python_argv(python: Path, args, python_paths=(), *, root=None, cwd=None):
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
            json.dumps([str(path) for path in python_paths]), operation, target, *tail]


def probe_runtime(python: Path, system_root: Path):
    """Require the installed interpreter and the private temp directory to work before SCM ready."""
    import uuid
    from .headless_job import run_headless_process

    with appcontainer_profile("TeamUpVerify." + uuid.uuid4().hex,
                              provision=True, disposable=True) as box:
        result = run_headless_process(
            [str(python), "-I", "-B", "-c",
             "import tempfile; tempfile.TemporaryFile().close(); print('verifier-ready')"],
            profile_path(box), timeout=10, output_limit=4096,
            appcontainer=box, env=verification_environment(box, system_root),
        )
        if result.status != "exited" or result.exit_code or result.stdout.strip() != b"verifier-ready":
            raise PermissionError("verifier_runtime_probe_failed")
