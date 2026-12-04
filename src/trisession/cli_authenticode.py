"""Bind a registered CLI publisher to the exact signature accepted by Windows."""
from __future__ import annotations

import ctypes as ct
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import uuid


_OID = {"CN": "2.5.4.3", "O": "2.5.4.10", "L": "2.5.4.7", "S": "2.5.4.8", "C": "2.5.4.6",
        "SERIALNUMBER": "2.5.4.5", "category": "2.5.4.15", "city": "1.3.6.1.4.1.311.60.2.1.1",
        "state": "1.3.6.1.4.1.311.60.2.1.2", "country": "1.3.6.1.4.1.311.60.2.1.3"}


def _names(publisher, attributes, ev=()):
    base = (("CN", publisher), ("O", publisher), *attributes)
    result = {}
    for version in ((base, base + ev) if ev else (base,)):
        oid_fields, display_fields = [], []
        for label, value in version:
            quoted = '"' + value + '"' if ',' in value else value
            oid_fields.append(f"{_OID[label]}={quoted}")
            display_label = label if label in ("CN", "O", "L", "S", "C", "SERIALNUMBER") else "OID." + _OID[label]
            display_fields.append(f"{display_label}={quoted}")
        result[", ".join(oid_fields)] = ", ".join(display_fields)
    return result


# The short complete names come from the official-upgrade specification. EV
# variants are complete leaf subjects observed on the registered desktop files.
_PUBLISHERS = {
    "antigravity": _names("Google LLC", (("L", "Mountain View"), ("S", "California"), ("C", "US")),
                          (("SERIALNUMBER", "3582691"), ("category", "Private Organization"),
                           ("state", "Delaware"), ("country", "US"))),
    "kimicode": _names("NOVASCENT PRIVATE LIMITED", (("L", "Singapore"), ("C", "SG"))),
    "codex": _names("OpenAI OpCo, LLC", (("L", "San Francisco"), ("S", "California"), ("C", "US"))),
    "opencode": _names("Anomaly Innovations, Inc https://anoma.ly/", (("L", "Dover"), ("S", "Delaware"), ("C", "US"))),
    "dsh": _names("Hangzhou DeepSeek Artificial Intelligence Co., Ltd.",
                  (("L", "Hangzhou"), ("S", "Zhejiang"), ("C", "CN")),
                  (("city", "Hangzhou"), ("state", "Zhejiang"), ("country", "CN"),
                   ("SERIALNUMBER", "91330105MACPN4X08Y"), ("category", "Private Organization"))),
    "zcode": _names("北京智谱华章科技股份有限公司", (("S", "北京市"), ("C", "CN")),
                    (("SERIALNUMBER", "91110108MA01KP2T5U"), ("category", "Private Organization"),
                     ("city", "海淀区"), ("state", "北京市"), ("country", "CN"))),
}

DWORD, PTR, WSTR = ct.c_uint32, ct.c_void_p, ct.c_wchar_p


class _FileInfo(ct.Structure):
    _fields_ = [("size", DWORD), ("path", WSTR), ("file", PTR), ("subject", PTR)]


class _SignatureSettings(ct.Structure):
    _fields_ = [("size", DWORD), ("index", DWORD), ("flags", DWORD), ("secondary_count", DWORD),
                ("verified_index", DWORD), ("crypto_policy", PTR)]


class _TrustData(ct.Structure):
    _fields_ = [("size", DWORD), ("policy", PTR), ("sip", PTR), ("ui", DWORD), ("revocation", DWORD),
                ("choice", DWORD), ("file", ct.POINTER(_FileInfo)), ("action", DWORD), ("state", PTR),
                ("url", WSTR), ("flags", DWORD), ("ui_context", DWORD), ("settings", ct.POINTER(_SignatureSettings))]


class _Blob(ct.Structure):
    _fields_ = [("size", DWORD), ("data", PTR)]


class _Algorithm(ct.Structure):
    _fields_ = [("oid", PTR), ("parameters", _Blob)]


class _CertInfo(ct.Structure):
    # Only the prefix through Subject is read; all structures are Win32 ABI.
    _fields_ = [("version", DWORD), ("serial", _Blob), ("algorithm", _Algorithm), ("issuer", _Blob),
                ("not_before", DWORD * 2), ("not_after", DWORD * 2), ("subject", _Blob)]


class _CertContext(ct.Structure):
    _fields_ = [("encoding", DWORD), ("der", PTR), ("length", DWORD), ("info", ct.POINTER(_CertInfo)), ("store", PTR)]


class _ProviderCert(ct.Structure):
    _fields_ = [("size", DWORD), ("cert", ct.POINTER(_CertContext)), ("commercial", DWORD),
                ("trusted_root", DWORD), ("self_signed", DWORD), ("test", DWORD)]


class _Signer(ct.Structure):
    _fields_ = [("size", DWORD), ("verification_time", DWORD * 2), ("count", DWORD), ("certs", PTR),
                ("type", DWORD), ("signer_info", PTR), ("error", DWORD), ("counter_count", DWORD),
                ("counter_signers", PTR), ("chain_context", PTR)]


def _function(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.argtypes, fn.restype = args, result
    return fn


class _WindowsTrust:
    def __init__(self):
        # kernel32 is a KnownDLL. Bootstrap the OS-owned directory rather than
        # accepting SystemRoot or PATH from the desktop process environment.
        def load(name):
            return ct.WinDLL(str(name), use_last_error=True, winmode=0x800)
        kernel = load("kernel32.dll")
        system = ct.create_unicode_buffer(32768)
        size = _function(kernel, "GetSystemDirectoryW", DWORD, WSTR, DWORD)(system, len(system))
        if not 0 < size < len(system) or not Path(system.value).is_absolute():
            raise ValueError("signature_invalid")
        trust = load(Path(system.value) / "wintrust.dll")
        crypt = load(Path(system.value) / "crypt32.dll")
        self.final_path = _function(kernel, "GetFinalPathNameByHandleW", DWORD, PTR, WSTR, DWORD, DWORD)
        self.verify = _function(trust, "WinVerifyTrust", ct.c_int32, PTR, PTR, ct.POINTER(_TrustData))
        self.provider = _function(trust, "WTHelperProvDataFromStateData", PTR, PTR)
        self.signer = _function(trust, "WTHelperGetProvSignerFromChain", ct.POINTER(_Signer), PTR, DWORD, DWORD, DWORD)
        self.cert = _function(trust, "WTHelperGetProvCertFromChain", ct.POINTER(_ProviderCert), ct.POINTER(_Signer), DWORD)
        self.name = _function(crypt, "CertNameToStrW", DWORD, DWORD, ct.POINTER(_Blob), DWORD, WSTR, DWORD)
        self.open_root = _function(crypt, "CertOpenStore", PTR, PTR, DWORD, PTR, DWORD, WSTR)
        self.find_root = _function(crypt, "CertFindCertificateInStore", ct.POINTER(_CertContext),
                                   PTR, DWORD, DWORD, DWORD, ct.POINTER(_Blob), PTR)
        self.free_cert = _function(crypt, "CertFreeCertificateContext", DWORD, ct.POINTER(_CertContext))
        self.close_store = _function(crypt, "CertCloseStore", DWORD, PTR, DWORD)


_api = lru_cache(maxsize=1)(_WindowsTrust)  # prototype/DLL cache only, no cached trust verdicts
_ACTION = (ct.c_ubyte * 16).from_buffer_copy(uuid.UUID("00AAC56B-CD44-11D0-8CC2-00C04FC295EE").bytes_le)


def _machine_anchored(api, signer, store):
    if not signer or signer.contents.error or not 2 <= signer.contents.count <= 32:
        return False
    leaf = api.cert(signer, 0)
    root = api.cert(signer, signer.contents.count - 1)
    if (not leaf or not leaf.contents.cert or leaf.contents.self_signed or leaf.contents.test
            or not root or not root.contents.cert or root.contents.test):
        return False
    cert = root.contents.cert.contents
    if not cert.der or not 0 < cert.length <= 1024 * 1024:
        return False
    der = ct.string_at(cert.der, cert.length)
    digest_buffer = ct.create_string_buffer(hashlib.sha256(der).digest())
    hashed = _Blob(32, ct.cast(digest_buffer, PTR))
    # CERT_FIND_SHA256_HASH, queried only in LocalMachine\ROOT.
    match = api.find_root(store, 0x10001, 0, 22 << 16, ct.byref(hashed), None)
    if not match:
        return False
    try:
        return match.contents.length == cert.length and ct.string_at(match.contents.der, cert.length) == der
    finally:
        api.free_cert(match)


def _verified_subject(api, state, machine_store):
    provider = api.provider(state)
    if not provider or api.signer(provider, 1, False, 0):
        # The selected embedded signature must identify one primary signer.
        return None
    signer = api.signer(provider, 0, False, 0)
    if not _machine_anchored(api, signer, machine_store) or signer.contents.counter_count > 16:
        return None
    for index in range(signer.contents.counter_count):
        if not _machine_anchored(api, api.signer(provider, 0, True, index), machine_store):
            return None
    ctx = api.cert(signer, 0).contents.cert.contents
    if not ctx.info or not ctx.info.contents.subject.size:
        return None
    subject = ct.byref(ctx.info.contents.subject)
    flags = 0x02000002  # CERT_NAME_STR_REVERSE_FLAG | CERT_OID_NAME_STR (locale-independent OIDs)
    size = api.name(ctx.encoding, subject, flags, None, 0)
    if not 1 < size <= 8192:
        return None
    name = ct.create_unicode_buffer(size)
    if api.name(ctx.encoding, subject, flags, name, size) != size:
        return None
    return name[:size - 1]


def verify_cli_publisher(role: str, path: Path, handle: int) -> str:
    """Verify an open Windows HANDLE, returning the complete registered leaf DN.

    The caller owns the non-share-write/delete file handle and its directory
    guards, and keeps them alive through the actual use of the file.
    """
    if (os.name != "nt" or role not in _PUBLISHERS or not path.is_absolute()
            or type(handle) is not int or not 0 < handle < ct.c_void_p(-1).value):
        raise ValueError("signature_invalid")
    try:
        api = _api()
    except (OSError, AttributeError):
        raise ValueError("signature_invalid") from None
    final = ct.create_unicode_buffer(32768)
    length = api.final_path(handle, final, len(final), 0)
    if (not 0 < length < len(final) or not final.value.startswith("\\\\?\\")
            or os.path.normcase(final.value[4:]) != os.path.normcase(str(path))):
        raise ValueError("signature_invalid")
    if final.value[4:] != str(path):
        try:
            same = os.path.samefile(final.value, path)
        except OSError:
            same = False
        if not same:
            raise ValueError("signature_invalid")
    # CERT_STORE_PROV_SYSTEM_W, LOCAL_MACHINE | OPEN_EXISTING | READONLY.
    store = api.open_root(10, 0, None, 0x20000 | 0x4000 | 0x8000, "ROOT")
    if not store:
        raise ValueError("signature_invalid")
    file = _FileInfo(ct.sizeof(_FileInfo), str(path), handle, None)
    mismatch = False
    try:
        index, last = 0, 0
        while index <= last:
            settings = _SignatureSettings(ct.sizeof(_SignatureSettings), index, 3 if index == 0 else 1)
            data = _TrustData(size=ct.sizeof(_TrustData), ui=2, revocation=1, choice=1,
                              file=ct.pointer(file), action=1, flags=0x80 | 0x2000, settings=ct.pointer(settings))
            try:
                # GENERIC_VERIFY_V2, noninteractive, chain revocation excluding the root.
                status = api.verify(-1, ct.byref(_ACTION), ct.byref(data))
                if index == 0:
                    last = settings.secondary_count
                    if last > 16:
                        raise ValueError("signature_invalid")
                if status == 0 and data.state and settings.verified_index == index:
                    subject = _verified_subject(api, data.state, store)
                    if subject in _PUBLISHERS[role]:
                        return _PUBLISHERS[role][subject]
                    mismatch |= subject is not None
            finally:
                data.action = 2  # Pair every VERIFY, including failures, with WTD_STATEACTION_CLOSE.
                api.verify(-1, ct.byref(_ACTION), ct.byref(data))
            index += 1
    finally:
        api.close_store(store, 0)
    raise ValueError("publisher_mismatch" if mismatch else "signature_invalid")
