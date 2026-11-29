"""Windows CNG receipt signing for ephemeral tests and enrolled service keys."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
from hashlib import sha256
from hmac import compare_digest
import os
import re

from .admin_auth import (_ADVAPI32, _sid_to_string, _verify_p256_signature, get_current_windows_token_identity,
                         matches_service_worker_identity)
from .worktree_acl import _entries


_HEX_PAIR = re.compile(r"[0-9a-fA-F]{128}")
_PUBLIC_HEADER = b"ECS1" + (32).to_bytes(4, "little")


def verify_receipt(public_key_hex: str, payload: bytes, signature_hex: str) -> bool:
    """Verify raw P-256 X||Y and r||s hex against the exact payload bytes."""
    if (not isinstance(payload, bytes)
            or not isinstance(public_key_hex, str) or not _HEX_PAIR.fullmatch(public_key_hex)
            or not isinstance(signature_hex, str) or not _HEX_PAIR.fullmatch(signature_hex)):
        return False
    return _verify_p256_signature(
        bytes.fromhex(public_key_hex), payload, bytes.fromhex(signature_hex),
    )


def _configure_cng():
    api = ctypes.WinDLL("bcrypt.dll", winmode=0x00000800)  # Load from System32.
    handle = ctypes.c_void_p
    ptr = ctypes.POINTER(handle)
    word = wt.ULONG
    written = ctypes.POINTER(word)
    api.BCryptOpenAlgorithmProvider.argtypes = [ptr, wt.LPCWSTR, wt.LPCWSTR, word]
    api.BCryptGenerateKeyPair.argtypes = [handle, ptr, word, word]
    api.BCryptFinalizeKeyPair.argtypes = [handle, word]
    api.BCryptExportKey.argtypes = [handle, handle, wt.LPCWSTR, handle, word, written, word]
    api.BCryptSignHash.argtypes = [handle, handle, ctypes.c_char_p, word, handle, word, written, word]
    api.BCryptDestroyKey.argtypes = [handle]
    api.BCryptCloseAlgorithmProvider.argtypes = [handle, word]
    for fn in (api.BCryptOpenAlgorithmProvider, api.BCryptGenerateKeyPair,
               api.BCryptFinalizeKeyPair, api.BCryptExportKey, api.BCryptSignHash,
               api.BCryptDestroyKey, api.BCryptCloseAlgorithmProvider):
        fn.restype = wt.LONG  # NTSTATUS
    return api


def _check_status(status: int, operation: str) -> None:
    if status != 0:
        raise OSError(f"{operation} failed (NTSTATUS 0x{status & 0xffffffff:08X})")


class EphemeralReceiptSigner:
    """Manage an ephemeral Windows CNG key without exporting private material."""

    def __init__(self) -> None:
        self.public_key_hex = ""
        self._api = None
        self._algorithm = ctypes.c_void_p()
        self._key = ctypes.c_void_p()

    def __enter__(self) -> EphemeralReceiptSigner:
        if self._api is not None:
            raise RuntimeError("receipt signer is already active")
        if os.name != "nt":
            raise OSError("Windows CNG is required to sign receipts")
        self.public_key_hex = ""
        self._api = _configure_cng()
        try:
            _check_status(self._api.BCryptOpenAlgorithmProvider(
                ctypes.byref(self._algorithm), "ECDSA_P256", None, 0), "open P-256 provider")
            _check_status(self._api.BCryptGenerateKeyPair(
                self._algorithm, ctypes.byref(self._key), 256, 0), "generate P-256 key")
            _check_status(self._api.BCryptFinalizeKeyPair(self._key, 0), "finalize P-256 key")
            public = ctypes.create_string_buffer(72)
            length = wt.ULONG()
            _check_status(self._api.BCryptExportKey(
                self._key, None, "ECCPUBLICBLOB", public, len(public),
                ctypes.byref(length), 0), "export P-256 public key")
            if length.value != len(public) or not public.raw.startswith(_PUBLIC_HEADER):
                raise OSError("unexpected CNG P-256 public key format")
            self.public_key_hex = public.raw[len(_PUBLIC_HEADER):].hex()
            return self
        except BaseException:
            self._close()
            raise

    def sign(self, payload: bytes) -> str:
        """Sign exact payload bytes and return raw 64-byte r||s in hex."""
        if self._api is None or not self._key:
            raise RuntimeError("receipt signer is closed")
        if not isinstance(payload, bytes):
            raise TypeError("receipt payload must be bytes")
        digest = sha256(payload).digest()
        signature = ctypes.create_string_buffer(64)
        length = wt.ULONG()
        _check_status(self._api.BCryptSignHash(
            self._key, None, digest, len(digest), signature, len(signature),
            ctypes.byref(length), 0), "sign P-256 receipt")
        if length.value != len(signature):
            raise OSError("unexpected CNG P-256 signature length")
        return signature.raw.hex()

    def _close(self) -> None:
        if self._api is None:
            return
        try:
            if self._key:
                self._api.BCryptDestroyKey(self._key)
        finally:
            try:
                if self._algorithm:
                    self._api.BCryptCloseAlgorithmProvider(self._algorithm, 0)
            finally:
                self._key = ctypes.c_void_p()
                self._algorithm = ctypes.c_void_p()
                self._api = None

    def __exit__(self, exc_type, exc, traceback) -> None:
        self._close()


_NCRYPT_MACHINE_KEY = 0x20
_NCRYPT_SILENT = 0x40
_OWNER_AND_DACL_SECURITY_INFORMATION = 0x05
_SECURITY_DESCRIPTOR_PROTECTED_DACL = 0x1000
_SYSTEM_SID = "S-1-5-18"
_ADMINISTRATORS_SID = "S-1-5-32-544"
_GENERIC_READ = 0x80000000
_FILE_GENERIC_READ = 0x00120089
# Software KSP on the pilot Windows host retains GENERIC_READ next to its mapped read bits.
_SERVICE_KEY_RIGHTS = {_GENERIC_READ, _FILE_GENERIC_READ, _GENERIC_READ | _FILE_GENERIC_READ}


if os.name == "nt":
    _ADVAPI32.GetSecurityDescriptorOwner.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.BOOL),
    ]
    _ADVAPI32.GetSecurityDescriptorOwner.restype = wt.BOOL


def _assert_machine_key_permissions(descriptor, service_sid: str) -> None:
    owner, dacl = ctypes.c_void_p(), ctypes.c_void_p()
    present, defaulted = wt.BOOL(), wt.BOOL()
    control, revision = wt.WORD(), wt.DWORD()
    if (not _ADVAPI32.GetSecurityDescriptorControl(
            descriptor, ctypes.byref(control), ctypes.byref(revision))
            or not control.value & _SECURITY_DESCRIPTOR_PROTECTED_DACL
            or not _ADVAPI32.GetSecurityDescriptorOwner(
                descriptor, ctypes.byref(owner), ctypes.byref(defaulted))
            or not owner or _sid_to_string(owner) not in {_SYSTEM_SID, _ADMINISTRATORS_SID}
            or not _ADVAPI32.GetSecurityDescriptorDacl(
                descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted))
            or not present.value or not dacl):
        raise PermissionError("machine receipt key requires a protected administrator-owned DACL")

    expected_principals = {_SYSTEM_SID, _ADMINISTRATORS_SID, service_sid}
    for sid, rights, flags in _entries(dacl):
        if sid not in expected_principals:
            raise PermissionError("machine receipt key has an unexpected or repeated principal")
        if flags:
            raise PermissionError(f"machine receipt key access entry has flags 0x{flags:02X}")
        if sid == service_sid and rights not in _SERVICE_KEY_RIGHTS:
            raise PermissionError(f"machine receipt key service rights mismatch (mask 0x{rights:08X})")
        expected_principals.remove(sid)
    if expected_principals:
        raise PermissionError("machine receipt key is missing a required access entry")


def _configure_key_storage():
    api = ctypes.WinDLL("ncrypt.dll", winmode=0x00000800)
    handle = ctypes.c_void_p
    ptr = ctypes.POINTER(handle)
    word = wt.DWORD
    written = ctypes.POINTER(word)
    api.NCryptOpenStorageProvider.argtypes = [ptr, wt.LPCWSTR, word]
    api.NCryptOpenKey.argtypes = [handle, ptr, wt.LPCWSTR, word, word]
    api.NCryptGetProperty.argtypes = [handle, wt.LPCWSTR, handle, word, written, word]
    api.NCryptExportKey.argtypes = [handle, handle, wt.LPCWSTR, handle, handle, word, written, word]
    api.NCryptSignHash.argtypes = [handle, handle, ctypes.c_char_p, word, handle, word, written, word]
    api.NCryptFreeObject.argtypes = [handle]
    for fn in (api.NCryptOpenStorageProvider, api.NCryptOpenKey, api.NCryptGetProperty,
               api.NCryptExportKey, api.NCryptSignHash, api.NCryptFreeObject):
        fn.restype = wt.LONG
    return api


class EnrolledReceiptSigner:
    """Open an enrolled non-exportable key in its configured scope."""

    def __init__(self, key_name: str, *, expected_service_sid: str, expected_public_key_hex: str,
                 machine_key: bool = False, endpoint_id: str = "kimiwork", production_service: bool = False):
        valid_name = (isinstance(key_name, str) and (
            re.fullmatch(rf"teamup-{endpoint_id}-receipt-[A-Za-z0-9_-]{{1,48}}", key_name)
            or endpoint_id == 'codex' and re.fullmatch(r'teamup-codex-acceptor-[a-f0-9]{8}', key_name)))
        if (endpoint_id not in ("kimiwork", "kimicode", "antigravity", "codex") or not valid_name
                or not isinstance(expected_service_sid, str) or not re.fullmatch(r"S-1-5-21(?:-\d+){4}", expected_service_sid)
                or not isinstance(expected_public_key_hex, str) or not _HEX_PAIR.fullmatch(expected_public_key_hex)
                or not isinstance(machine_key, bool) or (machine_key and expected_service_sid.endswith("-500"))
                or not isinstance(production_service, bool) or (production_service and not machine_key)):
            raise ValueError("invalid receipt signer enrollment")
        self.key_name = key_name
        self.expected_service_sid = expected_service_sid
        self.expected_public_key_hex = expected_public_key_hex.lower()
        self.machine_key = machine_key
        self.production_service = production_service
        self._api = None
        self._provider = ctypes.c_void_p()
        self._key = ctypes.c_void_p()

    def _property(self, name: str) -> int:
        value, length = wt.DWORD(), wt.DWORD()
        _check_status(self._api.NCryptGetProperty(
            self._key, name, ctypes.byref(value), ctypes.sizeof(value), ctypes.byref(length), 0),
            "get CNG receipt key policy")
        if length.value != ctypes.sizeof(value):
            raise OSError("unexpected CNG receipt key policy format")
        return value.value

    def _assert_machine_permissions(self) -> None:
        size = wt.DWORD()
        _check_status(self._api.NCryptGetProperty(
            self._key, "Security Descr", None, 0, ctypes.byref(size),
            _OWNER_AND_DACL_SECURITY_INFORMATION), "size CNG receipt key descriptor")
        if not 20 <= size.value <= 65536:
            raise OSError("unexpected CNG receipt key descriptor size")
        descriptor = ctypes.create_string_buffer(size.value)
        _check_status(self._api.NCryptGetProperty(
            self._key, "Security Descr", descriptor, len(descriptor), ctypes.byref(size),
            _OWNER_AND_DACL_SECURITY_INFORMATION), "read CNG receipt key descriptor")
        if size.value != len(descriptor):
            raise OSError("unexpected CNG receipt key descriptor length")
        _assert_machine_key_permissions(descriptor, self.expected_service_sid)

    def __enter__(self) -> EnrolledReceiptSigner:
        if self._api is not None:
            raise RuntimeError("receipt signer is already active")
        if os.name != "nt":
            raise OSError("Windows CNG is required to sign receipts")
        token = get_current_windows_token_identity()
        if not token.identity_complete or token.user_sid != self.expected_service_sid:
            raise PermissionError("receipt signer requires the enrolled service account")
        if self.production_service:
            if not matches_service_worker_identity(token, self.expected_service_sid, production=True):
                raise PermissionError("machine receipt key requires the dedicated production service token")
        elif self.machine_key and (token.elevated or token.admin_group_present):
            raise PermissionError("machine receipt key requires the non-administrator service token")
        self._api = _configure_key_storage()
        try:
            _check_status(self._api.NCryptOpenStorageProvider(
                ctypes.byref(self._provider), "Microsoft Software Key Storage Provider", 0),
                "open receipt key provider")
            scope = _NCRYPT_MACHINE_KEY if self.machine_key else 0
            _check_status(self._api.NCryptOpenKey(
                self._provider, ctypes.byref(self._key), self.key_name, 0, scope | _NCRYPT_SILENT),
                "open enrolled receipt key")
            if self._property("Export Policy") != 0 or self._property("Key Type") != scope:
                raise PermissionError("receipt key must be non-exportable and match its enrolled scope")
            if self.machine_key:
                self._assert_machine_permissions()
            public, length = ctypes.create_string_buffer(72), wt.DWORD()
            _check_status(self._api.NCryptExportKey(
                self._key, None, "ECCPUBLICBLOB", None, public, len(public), ctypes.byref(length), 0),
                "export receipt public key")
            if (length.value != len(public) or not public.raw.startswith(_PUBLIC_HEADER)
                    or not compare_digest(public.raw[len(_PUBLIC_HEADER):].hex(), self.expected_public_key_hex)):
                raise PermissionError("enrolled receipt public key mismatch")
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def sign(self, payload: bytes) -> str:
        if self._api is None or not self._key:
            raise RuntimeError("receipt signer is closed")
        if not isinstance(payload, bytes):
            raise TypeError("receipt payload must be bytes")
        digest = sha256(payload).digest()
        signature, length = ctypes.create_string_buffer(64), wt.DWORD()
        _check_status(self._api.NCryptSignHash(
            self._key, None, digest, len(digest), signature, len(signature),
            ctypes.byref(length), _NCRYPT_SILENT), "sign receipt with enrolled key")
        if length.value != len(signature):
            raise OSError("unexpected CNG P-256 signature length")
        return signature.raw.hex()

    def __exit__(self, exc_type, exc, traceback) -> None:
        api, key, provider = self._api, self._key, self._provider
        self._api = None
        self._key = ctypes.c_void_p()
        self._provider = ctypes.c_void_p()
        if api is not None:
            try:
                if key:
                    api.NCryptFreeObject(key)
            finally:
                if provider:
                    api.NCryptFreeObject(provider)
