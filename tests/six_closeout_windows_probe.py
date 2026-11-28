"""High/Medium NTFS closeout probe using disposable worktrees; no real hosts.

The two modes must be started by a trusted launcher on the same desktop.  This
fixture never opens a production ledger or changes an existing worktree.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import ctypes
from ctypes import wintypes as wt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "tests")]

from scripts.kimiwork_pilot import git, seed_staging
from scripts.six_host_shared_pilot import _seal_shared_worktrees_after_stopped
from trisession import worktree_acl as acl
from trisession.admin_auth import (directory_physical_identity, read_path_security_info, verify_protected_path,
                                  _query_token_info, _sid_to_string)
from worktree_acl_windows_probe import attempt, protect_setup_tree, write


_HIGH_OUTPUTS = frozenset({"six-pre-normalize", "six-before", "six-sealed", "six-release", "six-result"})


def output_dir(exchange: Path) -> Path:
    tag = exchange.name.removeprefix("teamup-six-closeout-exchange-")
    if not re.fullmatch(r"[a-f0-9]{8}", tag):
        raise ValueError("invalid fixture exchange tag")
    return Path(os.environ["ProgramData"]) / ("TeamUpR9SixAclExchange-" + tag) / "out"


def input_dir(exchange: Path) -> Path:
    return output_dir(exchange).parent / "in"


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("length", wt.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wt.BOOL)]


def assert_admin_default_owner() -> None:
    get_process = acl._K32.GetCurrentProcess
    get_process.restype = ctypes.c_void_p
    token = ctypes.c_void_p()
    if not acl._ADVAPI32.OpenProcessToken(get_process(), 0x0008, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        data, size = _query_token_info(token, 4)  # TokenOwner
        if data is None or size < ctypes.sizeof(ctypes.c_void_p):
            raise PermissionError("fixture token owner unavailable")
        owner = ctypes.c_void_p.from_buffer(data)
        if _sid_to_string(owner) != acl._ADMINS:
            raise PermissionError("fixture token default owner is not Administrators")
    finally:
        acl._K32.CloseHandle(token)


def create_protected_root(path: Path, desktop_sid: str, service_sid: str) -> None:
    """Create the fixture root with its final owner and ACL in one operation."""
    descriptor = ctypes.c_void_p()
    sddl = (f"O:BAD:P(A;OICI;0x{acl._FILE_ALL_ACCESS:x};;;SY)"
            f"(A;OICI;0x{acl._FILE_ALL_ACCESS:x};;;BA)"
            f"(A;OICI;0x{acl._FILE_ALL_ACCESS:x};;;{service_sid})"
            f"(A;OICI;0x{acl._READ_EXECUTE:x};;;{desktop_sid})")
    if not acl._ADVAPI32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attrs = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        create = acl._K32.CreateDirectoryW
        create.argtypes = (wt.LPCWSTR, ctypes.c_void_p)
        create.restype = wt.BOOL
        if not create(str(path), ctypes.byref(attrs)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if descriptor.value:
            acl._K32.LocalFree(descriptor)


def secure_high_output(path: Path, payload: bytes) -> None:
    """Create a BA-owned file atomically; Medium must never own High output."""
    token = acl.get_current_windows_token_identity()
    if not token.elevated or not token.admin_group_enabled or not re.fullmatch(r"S-1-5-21(?:-[0-9]+){4}", token.user_sid):
        raise PermissionError("High output requires the registered desktop administrator")
    descriptor = ctypes.c_void_p()
    sddl = f"O:BAD:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;GR;;;{token.user_sid})"
    if not acl._ADVAPI32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    handle = None
    try:
        attrs = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        handle = acl._K32.CreateFileW(str(path), 0x40000000, 0, ctypes.byref(attrs), 1, 0x00200080, None)
        if not handle or handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        written = wt.DWORD()
        if not acl._K32.WriteFile(handle, payload, len(payload), ctypes.byref(written), None) or written.value != len(payload):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if handle and handle != ctypes.c_void_p(-1).value:
            acl._K32.CloseHandle(handle)
        if descriptor.value:
            acl._K32.LocalFree(descriptor)


def handoff(exchange: Path, name: str, data: dict) -> None:
    directory = output_dir(exchange) if name in _HIGH_OUTPUTS else input_dir(exchange)
    target = directory / (name + ".json")
    if name not in _HIGH_OUTPUTS:
        with target.open("x", encoding="utf-8") as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        with (directory / (name + ".ready")).open("x", encoding="ascii") as stream:
            stream.write("ready")
        return
    temp = directory / (name + "." + uuid.uuid4().hex + ".tmp")
    secure_high_output(temp, json.dumps(data).encode("utf-8"))
    # On Windows rename refuses to replace any existing target, including a link.
    os.rename(temp, target)


def read(exchange: Path, name: str, *, abort_on_release: bool = False) -> dict:
    directory = output_dir(exchange) if name in _HIGH_OUTPUTS else input_dir(exchange)
    target = directory / (name + ".json")
    deadline = time.monotonic() + 180
    while time.monotonic() <= deadline:
        if abort_on_release and os.path.lexists(output_dir(exchange) / "six-release.json"):
            raise RuntimeError("fixture coordinator aborted")
        if os.path.lexists(target) and (name in _HIGH_OUTPUTS or os.path.lexists(directory / (name + ".ready"))):
            # Hold the original file against replacement and writes while reading.
            # _open rejects reparse points and hard-linked files.
            with acl._open(target, access=acl._READ_CONTROL | 1, share=acl._FILE_SHARE_READ) as (handle, is_dir):
                if is_dir:
                    raise ValueError("invalid fixture message file")
                read_file = acl._K32.ReadFile
                read_file.argtypes = (wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID)
                read_file.restype = wt.BOOL
                data, count = ctypes.create_string_buffer(16385), wt.DWORD()
                if not read_file(handle, data, len(data), ctypes.byref(count), None):
                    raise ctypes.WinError(ctypes.get_last_error())
                if count.value > 16384:
                    raise ValueError("fixture message exceeds limit")
                return json.loads(data.raw[:count.value].decode("utf-8"))
        time.sleep(0.1)
    raise TimeoutError(name)


def protect_private_file(path: Path, service_sid: str) -> None:
    with acl._open(path, access=acl._READ_CONTROL | acl._WRITE_DAC) as (handle, directory):
        if directory:
            raise ValueError("fixture ledger must be a regular file")
        acl._set_acl(handle, [(sid, acl._FILE_ALL_ACCESS, 0)
                              for sid in (acl._SYSTEM, acl._ADMINS, service_sid)])


def request_write_dac(path: Path) -> None:
    handle = acl._K32.CreateFileW(str(path), acl._WRITE_DAC, 7, None, 3, 0, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    acl._K32.CloseHandle(handle)


def coordinator(exchange: Path, tag: str) -> None:
    token = acl.get_current_windows_token_identity()
    if (not token.identity_complete or not token.elevated or not token.admin_group_enabled
            or not re.fullmatch(r"[a-f0-9]{8}", tag)):
        raise PermissionError("High desktop token and isolated fixture tag required")
    assert_admin_default_owner()
    if (not exchange.is_absolute() or exchange.parent.resolve() != Path(os.environ["TEMP"]).resolve()
            or exchange.name != "teamup-six-closeout-exchange-" + tag or not exchange.is_dir()
            or any(exchange.iterdir())):
        raise ValueError("a new tagged fixture exchange under TEMP is required")
    exchange_info = read_path_security_info(exchange)
    if (not exchange_info.get("exists") or not exchange_info.get("isDir") or exchange_info.get("isReparse")
            or exchange_info.get("reparseAncestors")):
        raise ValueError("fixture exchange cannot use a reparse point")
    if not verify_protected_path(output_dir(exchange), private=False):
        raise PermissionError("fixture output directory must deny desktop writes")
    input_info = read_path_security_info(input_dir(exchange))
    if (not input_info.get("exists") or not input_info.get("isDir") or input_info.get("isReparse")
            or input_info.get("reparseAncestors")):
        raise ValueError("fixture input directory cannot use a reparse point")
    if not verify_protected_path(input_dir(exchange).parent, private=False):
        raise PermissionError("fixture input parent must deny desktop writes")
    # Grant the desktop only read + create-file on this directory. It cannot
    # change this directory's attributes, owner, DACL or reparse metadata.
    with acl._open(input_dir(exchange), access=acl._READ_CONTROL | acl._WRITE_DAC) as (handle, is_dir):
        if not is_dir:
            raise ValueError("fixture input must be a directory")
        input_entries = [(sid, acl._FILE_ALL_ACCESS, 3) for sid in (acl._SYSTEM, acl._ADMINS)]
        input_entries += [(token.user_sid, acl._READ_EXECUTE | 2, 0),
                          (token.user_sid, acl._FILE_ALL_ACCESS, 11)]
        acl._set_acl(handle, input_entries)
        owner, protected, actual = acl._read_acl(handle)
        if owner not in (acl._SYSTEM, acl._ADMINS) or not protected or actual != sorted(input_entries):
            raise PermissionError("fixture input directory ACL was not verified")
    root = Path(os.environ["ProgramData"]) / ("TeamUpR9SixTest-" + tag)
    if os.path.lexists(root):
        raise FileExistsError("isolated fixture root already exists")
    # An unassigned, syntactically valid service SID is sufficient for this ACL
    # fixture. Actual service-token and KSP tests remain separate requirements.
    service_sid = token.user_sid.rsplit("-", 1)[0] + "-2147483640"
    if service_sid == token.user_sid:
        raise ValueError("fixture identities must be distinct")
    create_protected_root(root, token.user_sid, service_sid)
    protect_setup_tree(root, token.user_sid, service_sid)
    main, staging, attempts, state = (root / "worktree-main", root / "staging.git",
                                       root / "attempts", root / ("six-test-" + tag))
    for path in (main, staging, attempts, state, state / "real", root / "diagnostics"):
        path.mkdir()
    policy = acl.WindowsWorktreeAcl(service_sid, token.user_sid)
    git(main, "init", "--quiet", "--template=")
    (main / "source.txt").write_bytes(b"fixture\n")
    git(main, "add", "--", "source.txt")
    git(main, "-c", "user.name=Team up fixture", "-c", "user.email=fixture@localhost",
        "commit", "--quiet", "-m", "fixture base")
    base = git(main, "rev-parse", "HEAD")
    seed_staging(main, staging, state / "fixture.bundle", base)
    roles = ("dsh", "opencode", "kimiwork", "kimicode", "antigravity")
    paths = {}
    for role in roles:
        path = attempts / ("fixture-" + role)
        git(staging, "worktree", "add", "--quiet", "-b", "teamup/fixture/" + role + "/a1", str(path), base)
        paths[role] = path
    ledger = state / "real" / "hub.sqlite3"
    deployment = "DEP-SIX-TEST-" + tag
    ledger_id = "LEDGER-SIX-TEST-" + tag
    with closing(sqlite3.connect(ledger)) as db:
        db.execute("CREATE TABLE ledger_meta(id INTEGER, deployment_id TEXT, ledger_instance_id TEXT)")
        db.execute("INSERT INTO ledger_meta VALUES(1,?,?)", (deployment, ledger_id))
        db.execute("CREATE TABLE attempts(task_id TEXT,role TEXT,attempt_no TEXT,state TEXT,write_state TEXT,"
                   "target_workspace TEXT,target_workspace_real TEXT,target_workspace_dev TEXT,target_workspace_ino TEXT)")
        for role in roles:
            path = paths[role]
            info = directory_physical_identity(str(path))
            if not info["ok"] or info["hasReparseAncestor"] or not info["device"] or not info["inode"]:
                raise RuntimeError("fixture worktree physical identity unavailable")
            phase = "handed_back" if role == "dsh" else "manual_awaiting_claim" if role == "antigravity" else "claimed"
            db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?)", (
                "T-isolated-fixture", role, "1", phase, "writing", str(path), info["realPath"],
                str(info["device"]), str(info["inode"])))
        db.commit()
    before = hashlib.sha256(ledger.read_bytes()).hexdigest()
    # Inspect and probe the actual Git-created tree before normalizing its ACLs.
    # TokenOwner was verified as BA before the fixture was created.
    for path in (main, staging, attempts):
        policy.require_protected(path, tree=True)
    handoff(exchange, "six-pre-normalize", {"root": str(root), "sidDigest": token.redacted()["sidDigest"]})
    pre = read(exchange, "six-pre-result")
    if pre.get("ok") is not True or len(pre.get("rows", [])) != 3:
        raise AssertionError("pre-normalization Medium WRITE_DAC denial unverified")
    protect_setup_tree(root, token.user_sid, service_sid)
    protect_private_file(ledger, service_sid)
    shared = {"deployment_id": deployment, "ledger_instance_id": ledger_id, "state_root": str(state),
              "service_sid": service_sid, "service_sid_mode": "token_user", "dsh_medium_client_sid": token.user_sid,
              "shared_ledger_test": True, "coordinator_pipe": rf"\\.\pipe\teamup-r9-six-{tag}",
              "pipe_io_timeout_sec": 5, "attempt_worktree": {"worktree_parent": str(attempts)}}
    activated = []
    report = None
    try:
        for role, path in paths.items():
            info = directory_physical_identity(str(path))
            frozen = (int(info["device"]), int(info["inode"]))
            if role in ("dsh", "antigravity"):
                policy.seal(path, expected_root=frozen)
            else:
                # Include a partially activated tree in the finally sweep.
                activated.append((path, frozen))
                policy.activate(path, expected_root=frozen)
        handoff(exchange, "six-before", {"root": str(root), "paths": {k: str(v) for k, v in paths.items()},
                                         "sidDigest": token.redacted()["sidDigest"]})
        if read(exchange, "six-writer-open").get("ok") is not True:
            raise RuntimeError("Medium writer fixture did not start")
        result = _seal_shared_worktrees_after_stopped(shared)
        by_role = {row.get("role"): row for row in result["worktrees"]}
        if (set(by_role) != set(roles) or not all(row["newWritesRevoked"] for row in by_role.values())
                or by_role["kimiwork"]["noOpenWriteHandles"] is not False
                or by_role["kimicode"]["noOpenWriteHandles"] is not True
                or result["writeAccessRevoked"] is not False or result["stopWriteProven"] is not False
                or hashlib.sha256(ledger.read_bytes()).hexdigest() != before):
            raise AssertionError("multi-worktree closeout fixture mismatch")
        handoff(exchange, "six-sealed", {"ok": True})
        medium = read(exchange, "six-medium-result")
        if medium.get("ok") is not True or medium.get("oldHandleStillWritable") is not True:
            raise AssertionError("Medium denial or existing-handle fixture mismatch")
        report = {"ok": True, "scope": "isolated_real_ntfs_high_medium_no_real_hosts",
                  "tag": tag, "roles": list(roles), "ledgerUnchanged": True,
                  "worktrees": result, "medium": medium, "preNormalization": pre}
    finally:
        errors = []
        for path, frozen in activated:
            try:
                policy.seal(path, require_no_write_handles=False, expected_root=frozen)
            except (OSError, ValueError, RuntimeError):
                errors.append(str(path))
        # The Medium fixture is allowed to close its test handle even on failure.
        try:
            handoff(exchange, "six-release", {"ok": not errors})
        except OSError:
            errors.append("exchange")
        if errors and sys.exc_info()[0] is None:
            raise RuntimeError("fixture cleanup unverified")
    if report is None:
        raise RuntimeError("fixture result missing")
    secure_high_output(root / "diagnostics" / "close.json", json.dumps(report, indent=2).encode("utf-8"))
    handoff(exchange, "six-result", {"ok": True, "report": str(root / "diagnostics" / "close.json")})


def desktop(exchange: Path) -> None:
    token = acl.get_current_windows_token_identity()
    if (not token.identity_complete or token.integrity_level != "Medium" or token.elevated
            or not token.admin_group_deny_only or token.admin_group_enabled):
        raise PermissionError("original unprivileged desktop token required")
    tag = exchange.name.removeprefix("teamup-six-closeout-exchange-")
    expected = {"dsh", "opencode", "kimiwork", "kimicode", "antigravity"}
    root = Path(os.environ["ProgramData"]) / ("TeamUpR9SixTest-" + tag)
    pre = read(exchange, "six-pre-normalize", abort_on_release=True)
    if (not re.fullmatch(r"[a-f0-9]{8}", tag) or Path(pre["root"]) != root
            or pre["sidDigest"] != token.redacted()["sidDigest"]):
        raise PermissionError("desktop pre-normalization fixture identity mismatch")
    before_rows = [attempt("pre-normalization " + name, lambda path=path: request_write_dac(path), denied=True)
                   for name, path in (("main config", root / "worktree-main" / ".git" / "config"),
                                      ("staging config", root / "staging.git" / "config"),
                                      ("attempt file", root / "attempts" / "fixture-kimicode" / "source.txt"))]
    handoff(exchange, "six-pre-result", {"ok": len(before_rows) == 3 and all(row["ok"] for row in before_rows),
                                         "rows": before_rows})
    before = read(exchange, "six-before", abort_on_release=True)
    if before["sidDigest"] != token.redacted()["sidDigest"]:
        raise PermissionError("desktop identity differs from fixture owner")
    paths = {role: Path(value) for role, value in before["paths"].items()}
    if (set(paths) != expected or Path(before["root"]) != root
            or any(path != root / "attempts" / ("fixture-" + role) for role, path in paths.items())):
        raise ValueError("desktop fixture paths do not match the isolated deployment")
    for path in paths.values():
        info = directory_physical_identity(str(path))
        if not info.get("ok") or info.get("hasReparseAncestor"):
            raise ValueError("desktop fixture physical path is unavailable")
    with (paths["kimiwork"] / "source.txt").open("ab") as existing:
        handoff(exchange, "six-writer-open", {"ok": True})
        if read(exchange, "six-sealed", abort_on_release=True).get("ok") is not True:
            raise RuntimeError("fixture closeout did not complete")
        rows = []
        for role, path in paths.items():
            rows.append(attempt(role + " create after seal", lambda path=path: write(path / "new-denied.txt", create=True), denied=True))
            rows.append(attempt(role + " write after seal", lambda path=path: write(path / "source.txt"), denied=True))
            rows.append(attempt(role + " delete after seal", lambda path=path: (path / "source.txt").unlink(), denied=True))
        existing.write(b"existing handle remains writable\n")
        existing.flush()
        handoff(exchange, "six-medium-result", {"ok": len(rows) == 15 and all(row["ok"] for row in rows),
                                                 "oldHandleStillWritable": True, "rows": rows})
        read(exchange, "six-release")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("coordinator", "desktop"))
    parser.add_argument("exchange", type=Path)
    parser.add_argument("--tag", default="")
    args = parser.parse_args()
    if args.mode == "coordinator":
        coordinator(args.exchange, args.tag)
    else:
        desktop(args.exchange)
