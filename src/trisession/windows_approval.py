"""Windows access boundaries for the same-desktop approval window."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sys

from .admin_auth import get_current_windows_token_identity, verify_protected_path


def protect_high_window(install_root: Path) -> None:
    """Protect only this process and its UI thread. Run before creating any windows."""
    token = get_current_windows_token_identity()
    if (not token.identity_complete or token.elevated is not True or token.is_admin is not True
            or token.integrity_level != "High" or token.ui_access is not False):
        raise PermissionError("审批小窗必须单独运行于 High IL")
    runtime = install_root / "runtime"
    exe = Path(sys.executable).absolute()
    if (not sys.flags.isolated or not sys.flags.no_site or exe.parent != runtime
            or Path(sys.base_prefix).absolute() != runtime or Path(sys.prefix).absolute() != runtime):
        raise PermissionError("审批小窗必须以受保护的内置解释器和隔离模式启动")
    tcl = runtime / "tcl" / "tcl8.6"
    tk = runtime / "tcl" / "tk8.6"
    for path in (install_root, exe, Path(__file__).absolute(),
                 install_root / "scripts" / "approval_window.py", tcl, tk):
        if not verify_protected_path(path, exact_trust=True):
            raise PermissionError("审批小窗需要受保护的启动文件和解释器")
    # Prevent the process environment from redirecting bundled Tcl/Tk code.
    os.environ["TCL_LIBRARY"] = str(tcl)
    os.environ["TK_LIBRARY"] = str(tk)
    os.environ.pop("TCLLIBPATH", None)

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetCurrentThread.restype = wintypes.HANDLE
    kernel.LocalFree.argtypes = (wintypes.HANDLE,)
    kernel.LocalFree.restype = wintypes.HANDLE
    convert = security.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)
    convert.restype = wintypes.BOOL
    set_security = security.SetKernelObjectSecurity
    set_security.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p)
    set_security.restype = wintypes.BOOL
    descriptor = ctypes.c_void_p()
    if not convert("O:BAG:BAD:P(A;;GA;;;SY)(A;;GA;;;BA)", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        for handle in (kernel.GetCurrentProcess(), kernel.GetCurrentThread()):
            # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
            if not set_security(handle, 5, descriptor):
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)
