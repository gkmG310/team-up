"""Windows CNG receipt signing for ephemeral tests and enrolled service keys."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
from hashlib import sha256
from hmac import compare_digest
import os
import re

from .admin_auth import _verify_p256_signature, get_current_windows_token_identity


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


_NCRYPT_SILENT = 0x40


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
    """Open an existing non-exportable, current-service-user key; never provision one."""

    def __init__(self, key_name: str, *, expected_service_sid: str, expected_public_key_hex: str):
        if (not isinstance(key_name, str) or not re.fullmatch(r"teamup-kimiwork-receipt-[A-Za-z0-9_-]{1,48}", key_name)
                or not isinstance(expected_service_sid, str) or not re.fullmatch(r"S-1-5-21(?:-\d+){4}", expected_service_sid)
                or not isinstance(expected_public_key_hex, str) or not _HEX_PAIR.fullmatch(expected_public_key_hex)):
            raise ValueError("invalid receipt signer enrollment")
        self.key_name = key_name
        self.expected_service_sid = expected_service_sid
        self.expected_public_key_hex = expected_public_key_hex.lower()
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

    def __enter__(self) -> EnrolledReceiptSigner:
        if self._api is not None:
            raise RuntimeError("receipt signer is already active")
        if os.name != "nt":
            raise OSError("Windows CNG is required to sign receipts")
        token = get_current_windows_token_identity()
        if not token.identity_complete or token.user_sid != self.expected_service_sid:
            raise PermissionError("receipt signer requires the enrolled service account")
        self._api = _configure_key_storage()
        try:
            _check_status(self._api.NCryptOpenStorageProvider(
                ctypes.byref(self._provider), "Microsoft Software Key Storage Provider", 0),
                "open receipt key provider")
            _check_status(self._api.NCryptOpenKey(
                self._provider, ctypes.byref(self._key), self.key_name, 0, _NCRYPT_SILENT),
                "open enrolled receipt key")
            if self._property("Export Policy") != 0 or self._property("Key Type") != 0:
                raise PermissionError("receipt key must be a non-exportable current-user key")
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
