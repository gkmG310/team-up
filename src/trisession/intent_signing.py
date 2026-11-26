"""Windows CNG receipt signing with an in-process, ephemeral P-256 key.

The helper is used by synthetic acceptance. Key enrollment and durable signing
identity are deployment concerns outside this helper.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
from hashlib import sha256
import os
import re

from .admin_auth import _verify_p256_signature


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
