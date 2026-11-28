"""Isolated Windows Machine KSP acceptance fixture."""
import argparse
from contextlib import contextmanager
import ctypes
from ctypes import wintypes as wt
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession.admin_auth import _ADVAPI32, _K32, get_current_windows_token_identity
from trisession.intent_signing import (
    EnrolledReceiptSigner, _check_status, _configure_key_storage, verify_receipt,
)

SCOPE = 0x20 | 0x40
NOT_FOUND = {0x80090011, 0x80090016}


@contextmanager
def provider():
    api = _configure_key_storage()
    handle = ctypes.c_void_p()
    _check_status(api.NCryptOpenStorageProvider(
        ctypes.byref(handle), "Microsoft Software Key Storage Provider", 0), "open provider")
    try:
        yield api, handle
    finally:
        api.NCryptFreeObject(handle)


def provision(name, sid):
    if not get_current_windows_token_identity().is_admin:
        raise PermissionError("fixture provisioning requires administrator")
    with provider() as (api, handle):
        pointer = ctypes.POINTER(ctypes.c_void_p)
        api.NCryptCreatePersistedKey.argtypes = [ctypes.c_void_p, pointer, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, wt.DWORD]
        api.NCryptSetProperty.argtypes = [ctypes.c_void_p, wt.LPCWSTR, ctypes.c_void_p, wt.DWORD, wt.DWORD]
        api.NCryptFinalizeKey.argtypes = [ctypes.c_void_p, wt.DWORD]
        api.NCryptDeleteKey.argtypes = [ctypes.c_void_p, wt.DWORD]
        api.NCryptCreatePersistedKey.restype = api.NCryptSetProperty.restype = wt.LONG
        api.NCryptFinalizeKey.restype = api.NCryptDeleteKey.restype = wt.LONG
        key, descriptor, size = ctypes.c_void_p(), ctypes.c_void_p(), wt.DWORD()
        owned = False
        try:
            _check_status(api.NCryptCreatePersistedKey(
                handle, ctypes.byref(key), "ECDSA_P256", name, 0, SCOPE), "create machine fixture key")
            owned = True
            for prop, value in (("Export Policy", 0), ("Key Usage", 2)):
                data = wt.DWORD(value)
                _check_status(api.NCryptSetProperty(
                    key, prop, ctypes.byref(data), ctypes.sizeof(data), 0), f"set {prop}")
            sddl = f"O:BAD:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GR;;;{sid})"
            if not _ADVAPI32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    sddl, 1, ctypes.byref(descriptor), ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            _check_status(api.NCryptSetProperty(
                key, "Security Descr", descriptor, size.value, 0x05), "set owner and DACL")
            _check_status(api.NCryptFinalizeKey(key, 0x40), "finalize machine fixture key")
            public = ctypes.create_string_buffer(72)
            length = wt.DWORD()
            _check_status(api.NCryptExportKey(
                key, None, "ECCPUBLICBLOB", None, public, len(public), ctypes.byref(length), 0),
                "export fixture public key")
            if length.value != 72 or public.raw[:8] != b"ECS1\x20\x00\x00\x00":
                raise RuntimeError("unexpected public key format")
            return {"public": public.raw[8:].hex(), "provisioned": True}
        except BaseException:
            if owned and api.NCryptDeleteKey(key, 0x40) == 0:
                key = ctypes.c_void_p()
            raise
        finally:
            if descriptor:
                _K32.LocalFree(descriptor)
            if key:
                api.NCryptFreeObject(key)


def test_service(name, sid, public):
    token = get_current_windows_token_identity()
    if (not token.identity_complete or token.user_sid != sid or token.elevated
            or token.admin_group_present):
        raise PermissionError("fixture service token not verified")
    signer = EnrolledReceiptSigner(
        name, expected_service_sid=sid, expected_public_key_hex=public, machine_key=True)
    export_statuses = []
    for attempt in range(2):
        message = f"teamup isolated receipt {attempt}".encode()
        with signer:
            signature = signer.sign(message)
            private, size = ctypes.create_string_buffer(256), wt.DWORD()
            try:
                denied = signer._api.NCryptExportKey(
                    signer._key, None, "ECCPRIVATEBLOB", None, private, len(private), ctypes.byref(size), 0)
            finally:
                ctypes.memset(private, 0, len(private))
            if (denied & 0xffffffff) not in {0x8009000B, 0x80090010, 0x80090029}:
                raise RuntimeError(f"unexpected private export result 0x{denied & 0xffffffff:08X}")
            export_statuses.append(f"0x{denied & 0xffffffff:08X}")
        if not verify_receipt(public, message, signature) or verify_receipt(public, message + b"modified", signature):
            raise RuntimeError("fixture signature verification failed")
    return {"open": 2, "verified": 2, "changedRejected": 2, "privateExported": 0,
            "privateExportDenied": 2, "exportStatuses": export_statuses,
            "keyDaclVerified": True, "token": token.redacted()}


def desktop_or_cleanup(mode, name, expected_public):
    token = get_current_windows_token_identity()
    if not token.identity_complete:
        raise PermissionError("fixture caller token unavailable")
    if mode == "desktop" and (token.elevated or token.integrity_level != "Medium"
                              or not token.admin_group_deny_only or token.admin_group_enabled):
        raise PermissionError("fixture needs a desktop Medium IL filtered administrator")
    if mode != "desktop" and not token.is_admin:
        raise PermissionError("fixture administration requires administrator")
    with provider() as (api, handle):
        key = ctypes.c_void_p()
        status = api.NCryptOpenKey(handle, ctypes.byref(key), name, 0, SCOPE) & 0xffffffff
        try:
            if mode == "desktop":
                if status not in NOT_FOUND | {5, 0x80070005, 0x80090010}:
                    raise RuntimeError(f"desktop open was not rejected (0x{status:08X})")
                return {"opened": 0, "denied": 1, "status": f"0x{status:08X}", "token": token.redacted(),
                        "observedUtc": datetime.now(timezone.utc).isoformat(), "fixtureName": name}
            if mode == "absent":
                if status == 0:
                    return {"exists": True}
                if status in NOT_FOUND:
                    return {"exists": False}
                raise RuntimeError(f"could not verify key absence (0x{status:08X})")
            if mode == "check":
                _check_status(status, "re-open live fixture key")
                public, size = ctypes.create_string_buffer(72), wt.DWORD()
                _check_status(api.NCryptExportKey(
                    key, None, "ECCPUBLICBLOB", None, public, len(public), ctypes.byref(size), 0),
                    "read live fixture public key")
                if size.value != 72 or public.raw[8:].hex() != expected_public:
                    raise RuntimeError("live fixture key did not match its provisioning public key")
                return {"exists": True, "pinnedPublicKey": True, "fixtureName": name,
                        "observedUtc": datetime.now(timezone.utc).isoformat()}
            if status == 0:
                api.NCryptDeleteKey.argtypes = [ctypes.c_void_p, wt.DWORD]
                api.NCryptDeleteKey.restype = wt.LONG
                _check_status(api.NCryptDeleteKey(key, 0x40), "delete fixture key")
                key = ctypes.c_void_p()
                status = api.NCryptOpenKey(handle, ctypes.byref(key), name, 0, SCOPE) & 0xffffffff
            if status not in NOT_FOUND:
                raise RuntimeError(f"could not verify fixture deletion (0x{status:08X})")
            return {"exists": False, "status": f"0x{status:08X}"}
        finally:
            if key:
                api.NCryptFreeObject(key)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("provision", "service", "desktop", "check", "cleanup", "absent"))
    parser.add_argument("name")
    parser.add_argument("--sid")
    parser.add_argument("--public")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"teamup-(?:(?:kimiwork|kimicode|antigravity)-receipt|codex-acceptor)-[a-f0-9]{8}", args.name):
        raise SystemExit("invalid isolated machine key name")
    if args.mode in ("provision", "service") and not re.fullmatch(r"S-1-5-21(?:-\d+){4}", args.sid or ""):
        raise SystemExit("invalid enrolled identity")
    try:
        if args.mode == "provision":
            result = provision(args.name, args.sid)
        elif args.mode == "service":
            result = test_service(args.name, args.sid, args.public)
        else:
            result = desktop_or_cleanup(args.mode, args.name, args.public)
    except (OSError, RuntimeError, ValueError) as error:
        result = {"error": str(error)}
    rendered = json.dumps(result, sort_keys=True)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return int("error" in result)


if __name__ == "__main__":
    raise SystemExit(main())
