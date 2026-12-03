"""NTFS permissions for the coordinator-owned repository and attempt worktrees."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import ctypes.wintypes as wt
import os
import re
from pathlib import Path
import re
import stat

from .admin_auth import (
    _ADVAPI32, _K32, _MODIFY_RIGHTS, _path_access_is_protected, _sid_to_string,
    get_current_windows_token_identity,
    verify_protected_path,
)

_SYSTEM = "S-1-5-18"
_ADMINS = "S-1-5-32-544"
_OWNER_RIGHTS = "S-1-3-4"
_SID = re.compile(r"S-1-\d+(?:-\d+)+\Z")
_READ_EXECUTE = 0x1200A9
_WRITE_CONTENTS = 0x000116
_DELETE = 0x010000
_READ_CONTROL = 0x020000
_WRITE_DAC = 0x040000
_FILE_ALL_ACCESS = 0x1F01FF
_DACL = 4
_PROTECTED_DACL = 0x80000000
_DACL_PROTECTED = 0x1000
_FILE_SHARE_READ = 1
_FILE_SHARE_WRITE = 2
_REPARSE = 0x400
_DIRECTORY = 0x10


class _FileInformation(ctypes.Structure):
    _fields_ = [
        ("attributes", wt.DWORD),
        ("created", wt.FILETIME),
        ("accessed", wt.FILETIME),
        ("written", wt.FILETIME),
        ("volume", wt.DWORD),
        ("size_high", wt.DWORD),
        ("size_low", wt.DWORD),
        ("links", wt.DWORD),
        ("index_high", wt.DWORD),
        ("index_low", wt.DWORD),
    ]


class _FileIdInfo(ctypes.Structure):
    _fields_ = [("volume", ctypes.c_uint64), ("file_id", ctypes.c_ubyte * 16)]


def _assert_handle_identity(handle: int, expected: tuple[int, int], path: Path) -> None:
    info = _FileIdInfo()
    if not _K32.GetFileInformationByHandleEx(handle, 18, ctypes.byref(info), ctypes.sizeof(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    if (info.volume, int.from_bytes(bytes(info.file_id), "little")) != expected:
        _fail("worktree_acl_root_identity_changed", path)


if os.name == "nt":
    _K32.GetFileInformationByHandle.argtypes = [wt.HANDLE, ctypes.POINTER(_FileInformation)]
    _K32.GetFileInformationByHandle.restype = wt.BOOL
    _K32.GetFileInformationByHandleEx.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    _K32.GetFileInformationByHandleEx.restype = wt.BOOL
    _K32.GetVolumeInformationW.argtypes = [
        wt.LPCWSTR, wt.LPWSTR, wt.DWORD, ctypes.POINTER(wt.DWORD),
        ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD), wt.LPWSTR, wt.DWORD,
    ]
    _K32.GetVolumeInformationW.restype = wt.BOOL
    _ADVAPI32.GetSecurityInfo.argtypes = [
        wt.HANDLE, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    _ADVAPI32.GetSecurityInfo.restype = wt.DWORD
    _ADVAPI32.SetSecurityInfo.argtypes = [
        wt.HANDLE, wt.DWORD, wt.DWORD, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p,
    ]
    _ADVAPI32.SetSecurityInfo.restype = wt.DWORD
    _ADVAPI32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wt.BOOL), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wt.BOOL),
    ]
    _ADVAPI32.GetSecurityDescriptorDacl.restype = wt.BOOL
    _ADVAPI32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wt.WORD), ctypes.POINTER(wt.DWORD),
    ]
    _ADVAPI32.GetSecurityDescriptorControl.restype = wt.BOOL
    _ADVAPI32.GetAce.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    _ADVAPI32.GetAce.restype = wt.BOOL


def _fail(message: str, path: Path) -> None:
    raise PermissionError(f"{message}: {path}")


def _check_ntfs(path: Path) -> None:
    if os.name != "nt":
        _fail("worktree_acl_requires_windows", path)
    if not path.is_absolute() or not path.drive or path.drive.startswith("\\") or ".." in path.parts:
        _fail("worktree_acl_requires_local_absolute_path", path)
    filesystem = ctypes.create_unicode_buffer(32)
    if (not _K32.GetVolumeInformationW(
            path.anchor, None, 0, None, None, None, filesystem, len(filesystem))
            or filesystem.value.upper() != "NTFS"):
        _fail("worktree_acl_requires_ntfs", path)
    for item in (path, *path.parents):
        attrs = item.lstat().st_file_attributes
        if attrs & _REPARSE:
            _fail("worktree_acl_reparse_point", item)


@contextmanager
def _open(path: Path, *, access: int, share: int = _FILE_SHARE_READ | _FILE_SHARE_WRITE):
    handle = _K32.CreateFileW(str(path), access, share, None, 3, 0x02200000, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = _FileInformation()
        if not _K32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.attributes & _REPARSE:
            _fail("worktree_acl_reparse_point", path)
        directory = bool(info.attributes & _DIRECTORY)
        if not directory and info.links != 1:
            _fail("worktree_acl_hardlink", path)
        yield handle, directory
    finally:
        _K32.CloseHandle(handle)


@contextmanager
def hold_closed_file(path: Path):
    """Require a regular NTFS file with no surviving writable handle."""
    _check_ntfs(path)
    with _open(path, access=1, share=_FILE_SHARE_READ) as (_, directory):
        if directory:
            _fail("worktree_acl_expected_file", path)
        yield


def _entries(dacl: ctypes.c_void_p) -> list[tuple[str, int, int]]:
    count = ctypes.c_ushort.from_address(dacl.value + 4).value
    entries = []
    for index in range(count):
        ace = ctypes.c_void_p()
        if not _ADVAPI32.GetAce(dacl, index, ctypes.byref(ace)):
            raise ctypes.WinError(ctypes.get_last_error())
        ace_type, flags = ctypes.string_at(ace, 2)
        if ace_type != 0:
            raise PermissionError("worktree_acl_unexpected_ace")
        rights = ctypes.c_uint32.from_address(ace.value + 4).value
        sid = _sid_to_string(ctypes.c_void_p(ace.value + 8))
        entries.append((sid, rights, flags))
    return sorted(entries)


def _read_acl(handle: int) -> tuple[str, bool, list[tuple[str, int, int]]]:
    owner, dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    try:
        rc = _ADVAPI32.GetSecurityInfo(
            handle, 1, 1 | _DACL, ctypes.byref(owner), None,
            ctypes.byref(dacl), None, ctypes.byref(descriptor),
        )
        if rc:
            raise ctypes.WinError(rc)
        if not owner.value or not dacl.value:
            raise PermissionError("worktree_acl_security_descriptor_incomplete")
        control, revision = wt.WORD(), wt.DWORD()
        if not _ADVAPI32.GetSecurityDescriptorControl(
                descriptor, ctypes.byref(control), ctypes.byref(revision)):
            raise ctypes.WinError(ctypes.get_last_error())
        return _sid_to_string(owner), bool(control.value & _DACL_PROTECTED), _entries(dacl)
    finally:
        if descriptor.value:
            _K32.LocalFree(descriptor)


def _set_acl(handle: int, entries: list[tuple[str, int, int]]) -> None:
    descriptor = ctypes.c_void_p()
    dacl, present, defaulted = ctypes.c_void_p(), wt.BOOL(), wt.BOOL()
    inherit = {0: "", 3: "OICI", 11: "OICIIO"}
    sddl = "D:P" + "".join(
        f"(A;{inherit[flags]};0x{rights:x};;;{sid})" for sid, rights, flags in entries
    )
    if not _ADVAPI32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not _ADVAPI32.GetSecurityDescriptorDacl(
                descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not present.value or not dacl.value:
            raise PermissionError("worktree_acl_security_descriptor_incomplete")
        rc = _ADVAPI32.SetSecurityInfo(
            handle, 1, _DACL | _PROTECTED_DACL, None, None, dacl, None,
        )
        if rc:
            raise ctypes.WinError(rc)
    finally:
        _K32.LocalFree(descriptor)


class WindowsWorktreeAcl:
    def __init__(self, service_sid: str, desktop_sid: str):
        trusted = {_SYSTEM, _ADMINS, service_sid}
        if not _SID.fullmatch(service_sid) or not _SID.fullmatch(desktop_sid) or desktop_sid in trusted:
            raise ValueError("worktree_acl_requires_distinct_registered_windows_sids")
        self.service_sid = service_sid
        self.desktop_sid = desktop_sid
        self.trusted = trusted

    def require_protected(self, path: Path, *, tree: bool = False) -> None:
        """Check protected deployment inputs without changing a repository or parent."""
        _check_ntfs(path)
        if not verify_protected_path(path, service_sid=self.service_sid):
            _fail("worktree_acl_unprotected_path", path)
        if tree:
            self._require_protected_children(path, root=True)

    def _require_protected_children(self, path: Path, *, root: bool = False) -> None:
        with _open(path, access=_READ_CONTROL) as (_, directory):
            if not root and not _path_access_is_protected(
                    path, self.trusted, _MODIFY_RIGHTS, include_inherited_targets=directory):
                _fail("worktree_acl_unprotected_path", path)
            if directory:
                for child in path.iterdir():
                    # Verify each child under its still-open parent. The deployment ancestors
                    # were verified at the root and need not be rescanned for every file.
                    self._require_protected_children(child)

    def _require_coordinator(self, path: Path) -> None:
        token = get_current_windows_token_identity()
        if (not token.identity_complete or not (
                token.user_sid == self.service_sid or self.service_sid in token.group_sids
                or token.elevated and token.admin_group_enabled)):
            _fail("worktree_acl_requires_protected_coordinator", path)

    def activate(self, path: Path, *, expected_root: tuple[int, int] | None = None) -> None:
        """Grant the registered Desktop token ordinary file access within this checkout."""
        self._prepare(path)
        self._walk_apply(path, writable=True, root=True, expected_root=expected_root)

    def seal(self, path: Path, *, require_no_write_handles: bool = False,
             expected_root: tuple[int, int] | None = None) -> None:
        """Revoke new Desktop writes. Existing a1 handles are covered by its old lock."""
        self._prepare(path)
        if expected_root is None:
            self._walk_apply(path, writable=False, root=True)
        else:
            self._walk_apply(path, writable=False, root=True, expected_root=expected_root)
        if require_no_write_handles:
            # Run after the whole tree denies new writes. Reject any surviving open writable file.
            if expected_root is None:
                self._check_no_writers(path)
            else:
                self._check_no_writers(path, expected_root=expected_root)

    def _prepare(self, path: Path) -> None:
        _check_ntfs(path)
        self._require_coordinator(path)
        self.require_protected(path.parent)
        owner = self._owner(path)
        if owner not in self.trusted:
            _fail("worktree_acl_unprotected_attempt_owner", path)

    @staticmethod
    def _owner(path: Path) -> str:
        with _open(path, access=_READ_CONTROL) as (handle, directory):
            if not directory:
                _fail("worktree_acl_requires_attempt_directory", path)
            # Previous DACL may contain ACEs beyond this profile. Check owner independently.
            owner, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
            try:
                rc = _ADVAPI32.GetSecurityInfo(
                    handle, 1, 1, ctypes.byref(owner), None, None, None, ctypes.byref(descriptor),
                )
                if rc or not owner.value:
                    _fail("worktree_acl_attempt_owner_missing", path)
                return _sid_to_string(owner)
            finally:
                if descriptor.value:
                    _K32.LocalFree(descriptor)

    def _walk_apply(self, path: Path, *, writable: bool, root: bool,
                    expected_root: tuple[int, int] | None = None,
                    extra_read_only_sids: tuple[str, ...] = (),
                    skip_git: bool = False) -> None:
        with _open(path, access=_READ_CONTROL | _WRITE_DAC) as (handle, directory):
            if expected_root is not None:
                _assert_handle_identity(handle, expected_root, path)
            if root and writable:
                if not directory:
                    _fail("worktree_acl_requires_attempt_directory", path)
                pointer = path / ".git"
                if not stat.S_ISREG(pointer.lstat().st_mode):
                    _fail("worktree_acl_missing_git_pointer", pointer)
                # Protect .git before granting writes on the already-open parent.
                self._apply(pointer, writable=False, root=False)
            self._apply_open(handle, directory, writable=writable, root=root,
                             extra_read_only_sids=extra_read_only_sids)
            if directory:
                for child in path.iterdir():
                    if skip_git and root and child.name.casefold() == ".git":
                        continue
                    child_writable = writable and not (root and child.name.casefold() == ".git")
                    self._walk_apply(child, writable=child_writable, root=False,
                                     extra_read_only_sids=extra_read_only_sids, skip_git=False)

    def grant_read_only(self, path: Path, sid: str, *, expected_root: tuple[int, int],
                        package_sid: str | None = None) -> None:
        """Grant strictly read-only ACL on non-.git nodes of a sealed worktree to an isolated verifier SID."""
        if not isinstance(sid, str) or not sid.startswith("S-1-"):
            raise PermissionError("worktree_acl_invalid_verifier_sid")
        if sid in self.trusted or sid == self.desktop_sid:
            raise PermissionError("worktree_acl_verifier_sid_conflict")
        self._prepare(path)
        self._walk_apply(
            path,
            writable=False,
            root=True,
            expected_root=expected_root,
            extra_read_only_sids=(sid,) if package_sid is None else (sid, package_sid),
            skip_git=True,
        )

    def revoke_sid(self, path: Path, sid: str, *, expected_root: tuple[int, int]) -> None:
        """Revoke extra read-only verifier SID and restore exact baseline sealed ACLs."""
        if not isinstance(sid, str) or not sid.startswith("S-1-"):
            raise PermissionError("worktree_acl_invalid_verifier_sid")
        self._prepare(path)
        self._walk_apply(path, writable=False, root=True, expected_root=expected_root)

    def _apply(self, path: Path, *, writable: bool, root: bool) -> None:
        with _open(path, access=_READ_CONTROL | _WRITE_DAC) as (handle, directory):
            self._apply_open(handle, directory, writable=writable, root=root)

    def _expected_entries(self, directory: bool, *, writable: bool, root: bool,
                          extra_read_only_sids: tuple[str, ...] = ()) -> list:
        inheritance = 3 if directory else 0
        entries = [(sid, _FILE_ALL_ACCESS, inheritance) for sid in sorted(self.trusted)]
        # Owner Rights suppresses the owner's implicit WRITE_DAC on Desktop-created files.
        entries.append((_OWNER_RIGHTS, _READ_CONTROL, inheritance))
        desktop = _READ_EXECUTE
        if writable:
            desktop |= _WRITE_CONTENTS
            if not root:
                desktop |= _DELETE
        entries.append((self.desktop_sid, desktop, 0 if root and writable else inheritance))
        if root and writable:
            entries.append((self.desktop_sid, desktop | _DELETE, 11))
        for ro_sid in sorted(set(extra_read_only_sids)):
            if ro_sid and ro_sid not in self.trusted and ro_sid != self.desktop_sid:
                entries.append((ro_sid, _READ_EXECUTE, inheritance))
        return sorted(entries)

    def verify(self, path: Path, *, writable: bool, expected_root: tuple[int, int],
               require_no_write_handles: bool = False) -> None:
        """Read the complete ACL profile without granting, repairing, or closing handles."""
        self._prepare(path)
        self._verify_tree(path, writable=writable, root=True, expected_root=expected_root,
                          git_pointer=False)
        if require_no_write_handles:
            self._check_no_writers(path, expected_root=expected_root)

    def _verify_tree(self, path: Path, *, writable: bool, root: bool,
                     expected_root: tuple[int, int] | None, git_pointer: bool) -> None:
        with _open(path, access=_READ_CONTROL) as (handle, directory):
            if root:
                _assert_handle_identity(handle, expected_root, path)
            if (root and not directory) or (git_pointer and directory):
                _fail("worktree_acl_wrong_node_type", path)
            owner, protected, actual = _read_acl(handle)
            expected = self._expected_entries(directory, writable=writable, root=root)
            exact = protected and actual == expected
            inherited = (writable and not root and not protected and all(flags & 0x10 for _, _, flags in actual)
                         and sorted((sid, rights, flags & ~0x10) for sid, rights, flags in actual) == expected)
            owners = self.trusted if root or git_pointer else self.trusted | {self.desktop_sid}
            if owner not in owners or not (exact or inherited):
                _fail("worktree_acl_readback_mismatch", path)
            if directory:
                children = list(path.iterdir())
                if root and not any(child.name.casefold() == ".git" for child in children):
                    _fail("worktree_acl_missing_git_pointer", path)
                for child in children:
                    pointer = root and child.name.casefold() == ".git"
                    self._verify_tree(child, writable=writable and not pointer, root=False,
                                      expected_root=None, git_pointer=pointer)

    def _apply_open(self, handle: int, directory: bool, *, writable: bool, root: bool,
                    extra_read_only_sids: tuple[str, ...] = ()) -> None:
        entries = self._expected_entries(directory, writable=writable, root=root,
                                         extra_read_only_sids=extra_read_only_sids)
        _set_acl(handle, entries)
        owner, protected, actual = _read_acl(handle)
        if (owner not in self.trusted | {self.desktop_sid}
                or not protected or actual != sorted(entries)):
            raise PermissionError("worktree_acl_readback_mismatch")

    def _check_no_writers(self, path: Path, *, expected_root: tuple[int, int] | None = None) -> None:
        with _open(path, access=1, share=_FILE_SHARE_READ) as (handle, directory):
            if expected_root is not None:
                _assert_handle_identity(handle, expected_root, path)
            if directory:
                for child in path.iterdir():
                    self._check_no_writers(child)
