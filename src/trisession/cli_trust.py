"""Keep the verified executable and its pinned dependencies locked during use.

This guard does not approve or persist new pins and does not run CLI probes.
Its caller must keep the context alive until the child exits.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import uuid

from . import admin_auth, cc_switch_engine

_SHA = re.compile(r"[a-f0-9]{64}")
_WINDOWSAPPS_PROOF = "windowsapps-root.json"
_CODEX_PACKAGE = re.compile(r"OpenAI\.Codex_([0-9]+(?:\.[0-9]+){3})_x64__2p2nqsd0c76g0", re.I)
_OPT_IN = frozenset({"codex", "opencode", "zcode"})
_PATHS = {"kimicode": ".kimi-code/bin/kimi.exe", "antigravity": "AppData/Local/agy/bin/agy.exe"}
_OPENCODE = (".opencode/bin/opencode.exe", "AppData/Local/Programs/ai.opencode.desktop/resources/opencode-cli.exe")


def _digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _program_files():
    if os.name != "nt":
        raise ValueError("cli_untrusted_path")
    import ctypes
    from ctypes import wintypes
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    ole = ctypes.WinDLL("ole32", use_last_error=True)
    get = shell.SHGetKnownFolderPath
    get.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    get.restype = ctypes.c_long
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    folder = ctypes.create_string_buffer(uuid.UUID("905e63b6-c1bf-494e-b29c-65b732d3d21a").bytes_le)
    result = ctypes.c_void_p()
    if get(folder, 0, None, ctypes.byref(result)) != 0 or not result.value:
        raise ValueError("cli_untrusted_path")
    try:
        path = Path(ctypes.wstring_at(result.value))
    finally:
        ole.CoTaskMemFree(result)
    if not path.is_absolute():
        raise ValueError("cli_untrusted_path")
    return path


def _registered_codex():
    """Discover from AppX registration; never select an unregistered directory."""
    if os.name != "nt":
        raise ValueError("cli_untrusted_path")
    import ctypes
    from ctypes import wintypes

    system = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemDirectoryW
    system.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    system.restype = wintypes.UINT
    buf = ctypes.create_unicode_buffer(32768)
    count = system(buf, len(buf))
    if not 0 < count < len(buf):
        raise ValueError("cli_untrusted_path")
    exe = Path(buf.value) / "WindowsPowerShell/v1.0/powershell.exe"
    script = ("$ErrorActionPreference='Stop'; $env:PSModulePath=Join-Path $PSHOME 'Modules'; "
              "Get-AppxPackage -Name OpenAI.Codex -PackageTypeFilter Main | ForEach-Object {"
              "[pscustomobject]@{PackageFullName=$_.PackageFullName;InstallLocation=$_.InstallLocation;"
              "Family=$_.PackageFamilyName;Signature=$_.SignatureKind.ToString();Status=$_.Status.ToString();"
              "Development=$_.IsDevelopmentMode} "
              "} | ConvertTo-Json -Compress")
    try:
        p = subprocess.run([str(exe), "-NoProfile", "-NonInteractive", "-Command", script],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=8, check=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        if len(p.stdout) > 16384:
            raise ValueError
        entries = json.loads(p.stdout.decode("utf-8-sig"))
        entries = entries if isinstance(entries, list) else [entries]
        windowsapps = _program_files() / "WindowsApps"
        found = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if (entry.get("Family") != "OpenAI.Codex_2p2nqsd0c76g0"
                    or entry.get("Signature") != "Store" or entry.get("Status") != "Ok"
                    or entry.get("Development") is not False):
                continue
            name, location = entry.get("PackageFullName"), entry.get("InstallLocation")
            match = _CODEX_PACKAGE.fullmatch(name) if isinstance(name, str) else None
            if not match or not isinstance(location, str):
                continue
            directory = Path(location)
            if directory != windowsapps / name:
                continue
            found.append((tuple(int(x) for x in match[1].split(".")), directory / "app/resources/codex.exe"))
        if not found or len({p for _, p in found}) != len(found):
            raise ValueError
        highest = max(v for v, _ in found)
        paths = [p for v, p in found if v == highest]
        if len(paths) != 1:
            raise ValueError
        return paths[0]
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        raise ValueError("cli_untrusted_path") from None


def _expected_path(role, pin, home, allow_opt_in):
    if role in _OPT_IN and not allow_opt_in:
        raise ValueError("cli_untrusted_path")
    path = Path(pin["path"])
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("cli_untrusted_path")
    if role in _PATHS:
        valid = path == home / _PATHS[role]
    elif role == "opencode":
        valid = path in {home / relative for relative in _OPENCODE}
    elif role == "dsh":
        valid = path.name.casefold() == "deepseek harness.exe"
    elif role == "zcode":
        valid = path == Path(r"D:\Zcode\ZCode.exe")
    elif role == "codex":
        # The registration is the source of current path, not a caller-supplied
        # arbitrary old WindowsApps package path.
        return _registered_codex()
    else:
        valid = False
    if not valid:
        raise ValueError("cli_untrusted_path")
    return path


@contextmanager
def _hold_file(path):
    cc_switch_engine._assert_no_reparse_ancestors(path)
    if os.name != "nt":
        with path.open("rb") as stream:
            yield stream, None
        return
    import msvcrt
    handle = cc_switch_engine._win32_open_handle(path, access=0x80000000, share=0x1)
    fd = -1
    try:
        dos_path = cc_switch_engine._win32_verify_open_handle(handle, path.parent, is_dir=False)
        if Path(dos_path) != path:
            raise ValueError("cli_untrusted_path")
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        with os.fdopen(fd, "rb") as stream:
            yield stream, msvcrt.get_osfhandle(stream.fileno())
    finally:
        if fd == -1:
            import ctypes
            from ctypes import wintypes

            close = ctypes.windll.kernel32.CloseHandle
            close.argtypes = [wintypes.HANDLE]
            close.restype = wintypes.BOOL
            close(handle)


def _protected_dependency(path):
    return admin_auth.verify_protected_path(path) and admin_auth.verify_protected_path(path.parent)


def _nt_final_path(handle):
    """Read the kernel-resolved NT device path from the already held handle."""
    if os.name != "nt" or not isinstance(handle, int) or handle <= 0:
        raise ValueError("cli_untrusted_path")
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    func = kernel.GetFinalPathNameByHandleW
    func.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    func.restype = wintypes.DWORD
    buf = ctypes.create_unicode_buffer(32768)
    size = func(handle, buf, len(buf), 2)  # VOLUME_NAME_NT, normalized path
    if not 0 < size < len(buf) or not buf.value.startswith("\\Device\\"):
        raise ValueError("cli_untrusted_path")
    return buf.value.rstrip("\\")


def _kernel_file_identity(handle):
    import ctypes
    from ctypes import wintypes

    get = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandle
    get.argtypes = [wintypes.HANDLE, ctypes.POINTER(cc_switch_engine._BY_HANDLE_FILE_INFORMATION)]
    get.restype = wintypes.BOOL
    info = cc_switch_engine._BY_HANDLE_FILE_INFORMATION()
    if not get(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(info.dwVolumeSerialNumber), (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)


def _require_kernel_path(handle, path, expected_nt, *, is_dir):
    dos = cc_switch_engine._win32_verify_open_handle(handle, is_dir=is_dir)
    if Path(dos) != path or _nt_final_path(handle).casefold() != expected_nt.casefold():
        raise PermissionError("windowsapps_attestation_denied")


def _root_stat(root):
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & 0x400
            or info.st_dev <= 0 or info.st_ino <= 0):
        raise PermissionError("windowsapps_attestation_denied")
    return info


def _descriptor_digest(public_dir):
    if not admin_auth.verify_protected_path(public_dir) or not admin_auth.load_coordinator_client(public_dir):
        raise PermissionError("windowsapps_attestation_denied")
    descriptor = public_dir / "coordinator-client.json"
    with _hold_file(descriptor) as (stream, _):
        payload = stream.read(8193)
    if not 0 < len(payload) <= 8192:
        raise PermissionError("windowsapps_attestation_denied")
    return hashlib.sha256(payload).hexdigest()


def publish_windowsapps_proof(public_dir, *, set_owner):
    """Publish the read-only High IL root inspection under the deployment ACL."""
    public_dir = Path(public_dir)
    token = admin_auth.get_current_windows_token_identity()
    if (os.name != "nt" or not token.identity_complete or token.source != "windows_process_token"
            or token.elevated is not True or token.is_admin is not True or token.integrity_level != "High"
            or token.ui_access is not False or not callable(set_owner)):
        raise PermissionError("windowsapps_attestation_denied")
    descriptor_sha = _descriptor_digest(public_dir)
    program_files = _program_files()
    root = program_files / "WindowsApps"
    trusted = set(admin_auth._TRUSTED_INSTALL_OWNERS) | {admin_auth._WINDOWS_INSTALLER_ANCESTOR}
    target = public_dir / _WINDOWSAPPS_PROOF
    temporary = None
    with cc_switch_engine._pinned_open_dir(program_files) as pf_handle, cc_switch_engine._pinned_open_dir(root) as root_handle:
        # Program Files may legitimately have inherit-only CREATOR OWNER ACEs.
        # Check the actual Program Files entry and every ancestor for replacement.
        if (not admin_auth._path_access_is_protected(program_files, trusted, admin_auth._MODIFY_RIGHTS)
                or not all(admin_auth._path_access_is_protected(ancestor, trusted, admin_auth._REPLACE_CHILD_RIGHTS)
                           for ancestor in program_files.parents)
                or not admin_auth._path_access_is_protected(root, trusted, admin_auth._MODIFY_RIGHTS,
                                                            include_inherited_targets=True,
                                                            allow_users_read_execute_callback=True)):
            raise PermissionError("windowsapps_attestation_denied")
        native_program_files = _nt_final_path(pf_handle)
        native_root = native_program_files + "\\WindowsApps"
        _require_kernel_path(pf_handle, program_files, native_program_files, is_dir=True)
        _require_kernel_path(root_handle, root, native_root, is_dir=True)
        pf_volume, _ = _kernel_file_identity(pf_handle)
        volume, file_index = _kernel_file_identity(root_handle)
        st = _root_stat(root)
        if volume != pf_volume or (st.st_dev & 0xFFFFFFFF) != volume or st.st_ino != file_index:
            raise PermissionError("windowsapps_attestation_denied")
        document = {
            "schema": "teamup.windowsapps-root.v2",
            "publicDir": str(public_dir),
            "coordinatorSha256": descriptor_sha,
            "root": str(root),
            "ntRoot": native_root,
            "volume": volume,
            "device": str(st.st_dev),
            "fileIndex": str(file_index),
        }
        try:
            # The protected parent supplies the ordinary user's read-only ACE.
            # Set the trusted owner before making the temp file canonical.
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=public_dir,
                                             prefix=".windowsapps-root.", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(document, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            set_owner(temporary)
            if not admin_auth.verify_protected_path(temporary):
                raise PermissionError("windowsapps_attestation_denied")
            os.replace(temporary, target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return target


def _read_windowsapps_proof(public_dir, root, nt_root, volume):
    """Bind the protected record to the current physical root and deployment."""
    public_dir = Path(public_dir)
    proof_path = public_dir / _WINDOWSAPPS_PROOF
    if not admin_auth.verify_protected_path(proof_path):
        raise PermissionError("windowsapps_attestation_denied")
    with _hold_file(proof_path) as (stream, _):
        raw = stream.read(8193)
    if not 0 < len(raw) <= 8192:
        raise PermissionError("windowsapps_attestation_denied")
    try:
        def unique_pairs(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError
                result[key] = value
            return result

        proof = json.loads(raw, object_pairs_hook=unique_pairs)
        st = _root_stat(root)
        expected = {
            "schema": "teamup.windowsapps-root.v2",
            "publicDir": str(public_dir),
            "coordinatorSha256": _descriptor_digest(public_dir),
            "root": str(root),
            "ntRoot": nt_root,
            "volume": volume,
            "device": str(st.st_dev),
            "fileIndex": str(st.st_ino),
        }
        if (not isinstance(proof, dict) or type(proof.get("volume")) is not int
                or proof != expected or (st.st_dev & 0xFFFFFFFF) != volume):
            raise ValueError
    except (KeyError, TypeError, ValueError, OSError, UnicodeError):
        raise PermissionError("windowsapps_attestation_denied") from None


@contextmanager
def _hold_registered_codex(path, public_dir):
    """Pin the independently registered Store chain without opening its opaque root."""
    if os.name != "nt" or public_dir is None:
        raise PermissionError("windowsapps_attestation_denied")
    program_files = _program_files()
    root = program_files / "WindowsApps"
    package_dir = path.parent.parent.parent
    if (package_dir.parent != root or not _CODEX_PACKAGE.fullmatch(package_dir.name)
            or path != package_dir / "app/resources/codex.exe"):
        raise PermissionError("windowsapps_attestation_denied")
    # A standard Medium IL caller cannot open WindowsApps itself. Its non-write
    # ACL comes from the High IL proof, which identifies the very same current
    # directory by volume and file ID. Every accessible ancestor below it and
    # the executable are opened with OPEN_REPARSE_POINT and pinned by handles.
    with ExitStack() as stack:
        program_handle = stack.enter_context(cc_switch_engine._pinned_open_dir(program_files))
        nt_program_files = _nt_final_path(program_handle)
        volume, _ = _kernel_file_identity(program_handle)
        _require_kernel_path(program_handle, program_files, nt_program_files, is_dir=True)
        nt_root = nt_program_files + "\\WindowsApps"
        _read_windowsapps_proof(public_dir, root, nt_root, volume)

        directories = (package_dir, package_dir / "app", path.parent)
        for directory in directories:
            handle = stack.enter_context(cc_switch_engine._pinned_open_dir(directory))
            nt_path = nt_root + "\\" + str(directory.relative_to(root))
            _require_kernel_path(handle, directory, nt_path, is_dir=True)
            _require_same_volume(handle, volume)

        stream, handle = stack.enter_context(_hold_file(path))
        _require_kernel_path(handle, path, nt_root + "\\" + str(path.relative_to(root)), is_dir=False)
        _require_same_volume(handle, volume)
        # Reject relocation, descriptor replacement, and root proof changes
        # between the precheck and the pinned chain.
        _read_windowsapps_proof(public_dir, root, nt_root, volume)
        yield stream, handle


def _require_same_volume(handle, expected_volume):
    current, _ = _kernel_file_identity(handle)
    if current != expected_volume:
        raise PermissionError("windowsapps_attestation_denied")


@contextmanager
def _hold_cli_artifacts(role, pin, *, home=None, allow_opt_in=False, public_dir=None):
    if (not isinstance(pin, dict) or not isinstance(pin.get("path"), str)
            or not isinstance(pin.get("sha256"), str) or not _SHA.fullmatch(pin["sha256"])):
        raise ValueError("pin_mismatch")
    path = _expected_path(role, pin, Path.home() if home is None else Path(home), allow_opt_in)
    extra = {}
    if role == "dsh":
        extra = {"asarSha256": path.parent / "resources/app.asar"}
    elif role == "zcode":
        extra = {"entrySha256": path.parent / "resources/glm/zcode.cjs",
                 "providerSha256": path.parent / "resources/config/provider/zcode-builtin.json"}
    if any(not isinstance(pin.get(key), str) or not _SHA.fullmatch(pin[key]) for key in extra):
        raise ValueError("pin_mismatch")
    with ExitStack() as stack:
        files = {"sha256": path, **extra}
        streams = {}
        for item in files.values():
            if role == "codex":
                streams[item] = stack.enter_context(_hold_registered_codex(item, public_dir))
                continue
            # Hold every ancestor against replacement, then the file itself
            # against write/delete, through the caller's use.
            for directory in reversed(item.parent.parents):
                stack.enter_context(cc_switch_engine._pinned_open_dir(directory))
            stack.enter_context(cc_switch_engine._pinned_open_dir(item.parent))
            identity = admin_auth.directory_physical_identity(str(item))
            if (identity.get("hasReparseAncestor") or Path(identity.get("realPath", "")) != item
                    or not item.is_file() or item.stat().st_nlink != 1):
                raise ValueError("cli_untrusted_path")
            streams[item] = stack.enter_context(_hold_file(item))
        hashes = {}
        for key, item in files.items():
            stream, _handle = streams[item]
            h = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1048576), b""):
                h.update(chunk)
            hashes[key] = h.hexdigest()
        yield path, extra, streams, hashes


@contextmanager
def verified_cli(role, pin, *, home=None, allow_opt_in=False, public_dir=None):
    with _hold_cli_artifacts(role, pin, home=home, allow_opt_in=allow_opt_in, public_dir=public_dir) as artifacts:
        path, extra, streams, hashes = artifacts
        main_changed = hashes["sha256"] != pin["sha256"] or path != Path(pin["path"])
        changed_dependencies = [item for key, item in extra.items() if hashes[key] != pin[key]]
        trust_mode = "pinned_sha256"
        publisher = None
        if main_changed or role == "codex":
            from .cli_authenticode import verify_cli_publisher
            publisher = verify_cli_publisher(role, path, streams[path][1])
        if main_changed:
            trust_mode = "authenticode_publisher"
        # A changed unsigned companion is eligible for automatic acceptance
        # only as part of an official update in trusted, non-writable storage.
        if changed_dependencies and (
            not main_changed or not publisher or not all(_protected_dependency(item) for item in changed_dependencies)
        ):
            raise ValueError("repin_required")
        actual_pin = {**pin, "path": str(path), **hashes}
        if main_changed:
            # Do not attach the previously installed version to changed bytes.
            actual_pin["version"] = ""
        yield {"path": path, "sha256": hashes["sha256"], "version": actual_pin.get("version", ""),
               "trust_mode": trust_mode, "publisher": publisher,
               "dependencies": {key: {"path": str(item), "sha256": hashes[key]} for key, item in extra.items()},
               "pin_digest": _digest(actual_pin), "pin": actual_pin}


@contextmanager
def inspect_repin_candidate(role, pin):
    """Hold and fingerprint an official Electron candidate without executing it."""
    if role not in {"dsh", "zcode"}:
        raise ValueError("repin_role_unavailable")
    from .cli_authenticode import verify_cli_publisher

    with _hold_cli_artifacts(role, pin, allow_opt_in=True) as artifacts:
        path, extra, streams, hashes = artifacts
        publisher = verify_cli_publisher(role, path, streams[path][1])
        files = {}
        for key, item in {"sha256": path, **extra}.items():
            info = os.fstat(streams[item][0].fileno())
            if info.st_dev <= 0 or info.st_ino <= 0:
                raise ValueError("cli_untrusted_path")
            files[key] = {"path": str(item), "sha256": hashes[key],
                          "device": str(info.st_dev), "inode": str(info.st_ino)}
        yield {"pin": {**pin, "path": str(path), **hashes, "version": "unprobed"},
               "files": files, "publisher": publisher}
