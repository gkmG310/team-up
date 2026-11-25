"""Measure file and desktop rights with the current real Medium Windows token."""
import ctypes
from ctypes import wintypes as w
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from trisession.admin_auth import get_current_windows_token_identity

ready = Path(sys.argv[1])
report = json.loads(ready.read_text(encoding="utf-8-sig"))
identity = get_current_windows_token_identity()
if (not identity.identity_complete or identity.elevated or identity.integrity_level != "Medium"
        or not identity.admin_group_deny_only or identity.admin_group_enabled):
    raise SystemExit("unexpected Windows token")
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
user = ctypes.WinDLL("user32", use_last_error=True)
kernel.CreateFileW.argtypes = (w.LPCWSTR,w.DWORD,w.DWORD,w.LPVOID,w.DWORD,w.DWORD,w.HANDLE)
kernel.CreateFileW.restype = w.HANDLE
kernel.CloseHandle.argtypes = (w.HANDLE,)
user.OpenDesktopW.argtypes = (w.LPCWSTR,w.DWORD,w.BOOL,w.DWORD)
user.OpenDesktopW.restype = w.HANDLE
user.CloseDesktop.argtypes = (w.HANDLE,)
rights = {
    "write": 0x0002, "append": 0x0004, "delete": 0x10000, "change_attributes": 0x0100,
    "change_acl": 0x40000, "change_owner": 0x80000, "read": 0x0001,
}
root = Path(report["root"])
results = []
for path in [root/"state/real/hub.sqlite3", root/"state/proofs.sqlite3", root/"private/deployment.json", root/"deployment"]:
    for name, mask in rights.items():
        ctypes.set_last_error(0)
        h = kernel.CreateFileW(str(path), mask, 7, None, 3, 0x02000000, None)
        error = ctypes.get_last_error()
        success = bool(h and h != ctypes.c_void_p(-1).value)
        if success:
            kernel.CloseHandle(h)
        results.append({"file": path.relative_to(root).as_posix(), "right": name,
                        "denied": not success and error == 5, "winerror": error})
desktop = []
for name, mask in {"read_objects":1, "write_objects":0x80, "hooks":8, "switch":0x100}.items():
    ctypes.set_last_error(0)
    h = user.OpenDesktopW(report["approverDesktopFixture"], 0, False, mask)
    error = ctypes.get_last_error()
    if h:
        user.CloseDesktop(h)
    desktop.append({"right":name, "denied": not h and error == 5, "winerror":error})
data = {"token":identity.redacted(), "files":results, "desktopFixture":desktop,
        "realApprovalInteractionTested":False, "inputEventsSent":0,
        "ok":all(r["denied"] for r in results+desktop)}
Path(sys.argv[2]).write_text(json.dumps(data, indent=2)+"\n", encoding="utf-8")
Path(str(ready)+".done").touch()
raise SystemExit(0 if data["ok"] else 1)
