"""Two real Windows tokens and disposable NTFS worktrees, with no host activity."""
import argparse
import ctypes
from ctypes import wintypes as wt
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from trisession import worktree_acl as acl


COORDINATOR_MESSAGES = {"before", "await-sealed-probe", "active", "close-writer", "sealed"}


def inbox(exchange, name):
    member = "from-coordinator" if name in COORDINATOR_MESSAGES else "from-desktop"
    return exchange / member if (exchange / member).is_dir() else exchange


def handoff(exchange, name, data):
    exchange = inbox(exchange, name)
    temp = exchange / (name + ".tmp")
    temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temp.replace(exchange / (name + ".json"))


def read(exchange, name):
    deadline = time.monotonic() + 180
    while time.monotonic() <= deadline:
        path = inbox(exchange, name) / (name + ".json")
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        time.sleep(0.1)
    raise TimeoutError(name)


def git(where, *args):
    run = subprocess.run(
        ["git", "-C", str(where), "-c", "core.autocrlf=false",
         "-c", "user.name=Team up Fixture", "-c", "user.email=fixture@localhost", *args],
        text=True, capture_output=True,
    )
    if run.returncode != 0:
        raise OSError(f"fixture git failed ({run.returncode}): {run.stderr.strip()}")
    return run.stdout.strip()


def protect_setup_tree(path, desktop_sid, service_sid):
    """Assign the bootstrap fixture objects to Administrators and set protected DACLs."""
    with acl._open(path, access=acl._READ_CONTROL | acl._WRITE_DAC | 0x80000) as (handle, directory):
        descriptor = ctypes.c_void_p()
        owner = ctypes.c_void_p()
        get_owner = acl._ADVAPI32.GetSecurityDescriptorOwner
        get_owner.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.BOOL)]
        get_owner.restype = wt.BOOL
        try:
            if (not acl._ADVAPI32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    "O:BA", 1, ctypes.byref(descriptor), None)
                    or not get_owner(descriptor, ctypes.byref(owner), ctypes.byref(wt.BOOL()))):
                raise ctypes.WinError(ctypes.get_last_error())
            status = acl._ADVAPI32.SetSecurityInfo(handle, 1, 1, owner, None, None, None)
            if status:
                raise ctypes.WinError(status)
        finally:
            if descriptor.value:
                acl._K32.LocalFree(descriptor)
        flags = 3 if directory else 0
        entries = [(sid, acl._FILE_ALL_ACCESS, flags) for sid in (acl._SYSTEM, acl._ADMINS, service_sid)]
        entries.append((desktop_sid, acl._READ_EXECUTE, flags))
        acl._set_acl(handle, entries)
        if directory:
            for child in path.iterdir():
                protect_setup_tree(child, desktop_sid, service_sid)


def coordinator(exchange):
    token = acl.get_current_windows_token_identity()
    if not (token.identity_complete and token.elevated and token.admin_group_enabled):
        raise PermissionError("High coordinator probe required")
    policy = acl.WindowsWorktreeAcl("S-1-5-19", token.user_sid)
    root = Path(os.environ["ProgramData"]) / ("TeamUpWorktreeAcl-" + uuid.uuid4().hex)
    root.mkdir()
    protect_setup_tree(root, token.user_sid, policy.service_sid)
    main, staging, attempts = (root / name for name in ("main", "staging.git", "attempts"))
    for path in (main, staging, attempts):
        path.mkdir()
    git(main, "init", "-q")
    (main / "source.txt").write_text("source\n", encoding="utf-8")
    git(main, "add", "source.txt")
    git(main, "commit", "-qm", "fixed fixture base")
    base = git(main, "rev-parse", "HEAD")
    git(staging, "init", "-q", "--bare")
    git(staging, "fetch", "--no-tags", str(main), base)
    a1, a2 = attempts / uuid.uuid4().hex, attempts / uuid.uuid4().hex
    git(staging, "worktree", "add", "-q", "-b", "teamup/fixture/dsh/a1", str(a1), base)
    git(staging, "worktree", "add", "-q", "-b", "teamup/fixture/dsh/a2", str(a2), base)
    for path in (main, staging, attempts):
        protect_setup_tree(path, token.user_sid, policy.service_sid)
    policy.require_protected(main, tree=True)
    policy.require_protected(staging, tree=True)
    policy.activate(a1)
    handoff(exchange, "before", {"root": str(root), "a1": str(a1), "a2": str(a2), "token": token.redacted()})
    assert read(exchange, "old-probe")["writeBeforeSeal"]
    policy.seal(a1)
    a2_stat = a2.stat()
    frozen = (a2_stat.st_dev, a2_stat.st_ino)
    policy.seal(a2, expected_root=frozen)
    policy.verify(a2, writable=False, expected_root=frozen)
    handoff(exchange, "await-sealed-probe", {"ok": True})
    assert read(exchange, "sealed-before-active")["ok"]
    policy.activate(a2, expected_root=frozen)
    handoff(exchange, "active", {"ok": True})
    active = read(exchange, "active-probe")
    assert active["ok"], active
    policy.verify(a2, writable=True, expected_root=frozen)
    assert (a2 / "native-child" / "nested.txt").read_bytes() == b"desktop inherited file"
    try:
        policy.seal(a2, require_no_write_handles=True, expected_root=frozen)
    except OSError as exc:
        if exc.winerror != 32:
            raise
        open_writer_blocked = True
    else:
        raise AssertionError("A surviving write handle did not block commit eligibility")
    handoff(exchange, "close-writer", {"ok": True})
    assert read(exchange, "closed")["ok"]
    policy.seal(a2, require_no_write_handles=True, expected_root=frozen)
    policy.verify(a2, writable=False, expected_root=frozen)
    git(a2, "-c", f"safe.directory={a2.as_posix()}", "add", "--", "child.txt")
    git(a2, "-c", f"safe.directory={a2.as_posix()}", "commit", "-qm", "sealed result")
    commit = git(staging, "rev-parse", "refs/heads/teamup/fixture/dsh/a2")
    assert commit != base
    handoff(exchange, "sealed", {"commit": commit, "openWriterBlocked": open_writer_blocked,
                                   "inheritedAclVerified": True, "sealedAclVerified": True})
    assert read(exchange, "closed-probe")["ok"]


def attempt(label, operation, *, denied=False):
    try:
        operation()
        return {"case": label, "ok": not denied, "winerror": 0}
    except OSError as exc:
        return {"case": label, "ok": denied and exc.winerror == 5, "winerror": exc.winerror}


def write(path, *, create=False):
    # Python's CRT open translates native ERROR_ACCESS_DENIED to errno only.
    # Use CreateFileW so the evidence records the actual NTFS denial.
    handle = acl._K32.CreateFileW(str(path), 4, 7, None, 1 if create else 4, 0, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        written = wt.DWORD()
        if not acl._K32.WriteFile(handle, b"probe", 5, ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if written.value != 5:
            raise OSError("partial probe write")
    finally:
        acl._K32.CloseHandle(handle)


def child(root, a1, a2):
    main, staging = root / "main", root / "staging.git"
    path = a2 / "child.txt"
    results = [attempt("a2 child file write", lambda: path.write_bytes(b"a2 native child\n"))]
    nested = a2 / "native-child"
    results.append(attempt("a2 native child directory", nested.mkdir))
    results.append(attempt("a2 native nested file", lambda: (nested / "nested.txt").write_bytes(
        b"desktop inherited file")))
    for name, directory in (("a1", a1), ("main", main)):
        file = directory / "source.txt"
        results += [
            attempt(name + " append", lambda: write(file), denied=True),
            attempt(name + " delete", lambda: file.unlink(), denied=True),
            attempt(name + " new file", lambda: write(directory / "bad", create=True), denied=True),
        ]
    for name, target in (
        ("main refs", main / ".git" / "refs" / "bad"),
        ("staging refs", staging / "refs" / "bad"),
        ("staging hooks", staging / "hooks" / "bad"),
        ("staging config", staging / "config"),
        ("a2 git pointer", a2 / ".git"),
    ):
        results.append(attempt(name, lambda: write(target), denied=True))
    results.append(attempt("a2 git pointer delete", lambda: (a2 / ".git").unlink(), denied=True))
    print(json.dumps(results))


def desktop(exchange):
    token = acl.get_current_windows_token_identity()
    if not (token.identity_complete and token.integrity_level == "Medium" and not token.elevated
            and token.admin_group_deny_only and not token.admin_group_enabled):
        raise PermissionError("untouched Medium Desktop probe required")
    before = read(exchange, "before")
    assert before["token"]["sidDigest"] == token.redacted()["sidDigest"]
    root, a1, a2 = (Path(before[key]) for key in ("root", "a1", "a2"))
    (a1 / "old-active.txt").write_bytes(b"old attempt previously writable")
    handoff(exchange, "old-probe", {"writeBeforeSeal": True})
    assert read(exchange, "await-sealed-probe")["ok"]
    sealed_before = attempt("a2 create before approval", lambda: write(a2 / "early", create=True), denied=True)
    handoff(exchange, "sealed-before-active", {"ok": sealed_before["ok"], "row": sealed_before})
    assert read(exchange, "active")["ok"]
    rows = json.loads(subprocess.check_output(
        [sys.executable, "-IB", __file__, "child", str(root), str(a1), str(a2)], text=True,
    ))
    with (a2 / "source.txt").open("ab"):
        handoff(exchange, "active-probe", {"ok": all(row["ok"] for row in rows), "rows": rows})
        assert read(exchange, "close-writer")["ok"]
    handoff(exchange, "closed", {"ok": True})
    sealed = read(exchange, "sealed")
    post = [
        attempt("a2 new file after handback", lambda: write(a2 / "denied", create=True), denied=True),
        attempt("a2 delete after handback", (a2 / "child.txt").unlink, denied=True),
    ]
    report = {"ok": all(row["ok"] for row in rows + post), "token": token.redacted(),
              "active": rows, "after": post, **sealed}
    handoff(exchange, "closed-probe", report)
    print(json.dumps(report, indent=2))
    assert report["ok"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["coordinator", "desktop", "child"])
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    {"coordinator": coordinator, "desktop": desktop, "child": child}[args.mode](*args.paths)
