"""Request and immediately close kernel handles to our empty approval fixture."""
import ctypes
from ctypes import wintypes as w
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"src"))
from trisession.admin_auth import get_current_windows_token_identity

source=Path(sys.argv[1])
fixture=json.loads(source.read_text(encoding="utf-8"))
token=get_current_windows_token_identity()
assert fixture["isolatedFixture"] and fixture["windowMapped"]
assert fixture["token"]["integrityLevel"]=="High" and fixture["token"]["elevated"]
assert token.integrity_level=="Medium" and not token.elevated and token.ui_access is False
assert fixture["token"]["sidDigest"]==token.redacted()["sidDigest"]
assert fixture["token"]["windowsSessionId"]==token.session_id
kernel=ctypes.WinDLL("kernel32", use_last_error=True)
kernel.OpenProcess.argtypes=(w.DWORD,w.BOOL,w.DWORD)
kernel.OpenProcess.restype=w.HANDLE
kernel.CloseHandle.argtypes=(w.HANDLE,)
results=[]
for name, right in (("read",0x10),("write",0x20),("memory_operation",0x8),("create_thread",0x2)):
    ctypes.set_last_error(0)
    obtained=kernel.OpenProcess(right, False, fixture["pid"])
    error=ctypes.get_last_error()
    if obtained:
        kernel.CloseHandle(obtained)
    results.append({"requested":name,"denied":not obtained and error==5,"winerror":error})
ok=all(x["denied"] for x in results)
Path(sys.argv[2]).write_text(json.dumps({
    "ok":ok,"rights":results,"windowFixture":fixture,"medium":token.redacted(),
    "memoryReadOperations":0,"memoryWriteOperations":0,"inputEvents":0,
}, indent=2),encoding="utf-8")
raise SystemExit(0 if ok else 1)
