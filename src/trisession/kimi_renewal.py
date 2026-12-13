"""Run official Kimi login in a private profile and publish only native credentials."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
import tomllib

if os.name == "nt":
    from ctypes import wintypes
else:
    wintypes = None

from . import cc_switch_engine as profile_io

MANAGED_ACCOUNT = "managed:kimi-code"
POOL_ID = "kimi-official-" + hashlib.sha256(MANAGED_ACCOUNT.encode()).hexdigest()[:8]
REGIONS = ("mainland-cn", "global")
MAX_TOKEN_BYTES = 64 * 1024


class KimiAuthError(RuntimeError):
    pass


def credential_name(region: str) -> str:
    if region == "mainland-cn":
        return "kimi-code.json"
    if region == "global":
        material = b'{"oauthHost":"https://auth.kimi.ai","baseUrl":"https://api.kimi.ai/coding/v1"}'
        return "kimi-code-env-" + hashlib.sha256(material).hexdigest()[:16] + ".json"
    raise ValueError("invalid Kimi region")


def _read(root: Path, path: Path, limit: int = MAX_TOKEN_BYTES) -> bytes | None:
    try:
        return profile_io._pinned_read_bytes(path, expected_root=root, max_bytes=limit)
    except FileNotFoundError:
        return None


def _token_fields(raw: bytes | None) -> dict:
    try:
        entry = json.loads(raw or b"{}")
    except (ValueError, UnicodeError):
        raise KimiAuthError("kimi_credential_unverified") from None
    if not isinstance(entry, dict):
        raise KimiAuthError("kimi_credential_unverified")
    return entry


def token_expiry(entry: dict) -> float | None:
    value = entry.get("expires_at")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 10**12 else value
        if math.isfinite(seconds):
            return seconds
    return None


def _secret(entry: dict, key: str) -> bool:
    value = entry.get(key)
    return (isinstance(value, str) and bool(value) and len(value) <= 8192
            and value.isascii() and not any(c.isspace() or ord(c) < 32 for c in value))


@dataclass(frozen=True)
class ManagedProfile:
    root: Path
    region: str
    config: bytes | None
    credential: Path


def managed_profile(home: Path) -> ManagedProfile:
    """Resolve the official profile without treating a switcher account as Desktop OAuth."""
    root = home / ".kimi-code"
    raw = _read(home, root / "config.toml", 1024 * 1024)
    marker = _read(home, root / "region", 32)
    try:
        config = tomllib.loads(raw.decode("utf-8-sig")) if raw else {}
        provider = config.get("providers", {}).get(MANAGED_ACCOUNT, {})
        oauth_key = provider.get("oauth", {}).get("key")
        region = marker.decode("ascii").strip() if marker else "mainland-cn"
    except (AttributeError, ValueError, UnicodeError):
        raise KimiAuthError("kimi_config_invalid") from None
    if region not in REGIONS:
        raise KimiAuthError("kimi_region_mismatch")
    if not marker and (provider.get("base_url") == "https://api.kimi.ai/coding/v1"
                       or oauth_key == "oauth/" + Path(credential_name("global")).stem):
        region = "global"
    name = credential_name(region)
    if provider and (oauth_key != "oauth/" + Path(name).stem or
                     provider.get("base_url") != ("https://api.kimi.ai/coding/v1"
                                                 if region == "global" else "https://api.kimi.com/coding/v1")):
        raise KimiAuthError("kimi_region_mismatch")
    return ManagedProfile(root, region, raw, root / "credentials" / name)


def _read_credential(profile: ManagedProfile) -> bytes | None:
    return _read(profile.root, profile.credential)


def credential_digest(profile: ManagedProfile) -> str:
    return hashlib.sha256(_read_credential(profile) or b"").hexdigest()


def due_for_renewal(profile: ManagedProfile, *, force_on_401: bool = False) -> bool:
    entry = _token_fields(_read_credential(profile))
    expiry = token_expiry(entry)
    return _secret(entry, "refresh_token") and (force_on_401 or not _secret(entry, "access_token") or
                                                (expiry is not None and expiry <= time.time() + 30))


@contextmanager
def _credential_transaction(profile: ManagedProfile, expected: bytes | None, *, timeout_ms: int):
    """Use NTFS transaction isolation to make the native credential compare-and-set indivisible."""
    if os.name != "nt":
        raise KimiAuthError("credential_dialog_unavailable")
    import msvcrt

    root, target = profile.root, profile.credential
    profile_io._ensure_dir_pinned(target.parent, expected_root=root.parent, owner_only_dacl=True)
    ktm = ctypes.WinDLL("KtmW32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE
    word = wintypes.DWORD
    void = ctypes.c_void_p
    ktm.CreateTransaction.argtypes = [void, void, word, word, word, word, wintypes.LPWSTR]
    ktm.CreateTransaction.restype = handle
    ktm.CommitTransaction.argtypes = [handle]
    ktm.CommitTransaction.restype = wintypes.BOOL
    kernel.CreateFileTransactedW.argtypes = [wintypes.LPCWSTR, word, word, void, word, word,
                                             handle, handle, void, void]
    kernel.CreateFileTransactedW.restype = handle
    kernel.CloseHandle.argtypes = [handle]
    kernel.CloseHandle.restype = wintypes.BOOL
    invalid = void(-1).value

    with profile_io._pinned_open_dir(root), profile_io._pinned_open_dir(target.parent, root):
        profile_io._assert_no_reparse_ancestors(target)
        transaction = ktm.CreateTransaction(None, None, 0, 0, 0, timeout_ms, None)
        if not transaction or transaction == invalid:
            raise KimiAuthError("kimi_credential_commit_unavailable")
        native = None
        stream = None
        try:
            access = 0xC0000000 if expected is not None else 0xC0040000  # WRITE_DAC for a new credential
            native = kernel.CreateFileTransactedW(str(target), access, 0, None,
                                                    3 if expected is not None else 1,
                                                    0x00200000, None, transaction, None, None)
            if not native or native == invalid:
                if ctypes.get_last_error() in (2, 5, 32, 80, 183, 6800):
                    raise KimiAuthError("kimi_switch_conflict")
                raise KimiAuthError("kimi_credential_commit_unavailable")
            profile_io._win32_verify_open_handle(native, target.parent, is_dir=False)
            if expected is None:
                profile_io._set_owner_only_dacl_handle(native, is_dir=False)
            fd = msvcrt.open_osfhandle(native, os.O_RDWR | os.O_BINARY)
            native = None
            stream = os.fdopen(fd, "r+b")
            if expected is not None and stream.read(MAX_TOKEN_BYTES + 1) != expected:
                raise KimiAuthError("kimi_switch_conflict")

            def commit(value: bytes) -> None:
                stream.seek(0)
                stream.write(value)
                stream.truncate()
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                if not ktm.CommitTransaction(transaction):
                    raise KimiAuthError("kimi_credential_commit_unavailable")

            yield commit
        finally:
            if stream is not None:
                stream.close()
            if native and native != invalid:
                kernel.CloseHandle(native)
            kernel.CloseHandle(transaction)


def run_login(home: Path, *, region: str, mode: str, launch, cancelled, saw_challenge,
              force_on_401: bool = False, expected_digest: str | None = None) -> bool:
    """Pass an isolated profile to the official CLI. Return whether the credential changed."""
    if mode not in ("renew", "switch"):
        raise ValueError("invalid Kimi login mode")
    profile = managed_profile(home)
    if region != profile.region:
        raise KimiAuthError("kimi_region_mismatch")
    before = _read_credential(profile)
    if force_on_401 and hashlib.sha256(before or b"").hexdigest() != expected_digest:
        raise KimiAuthError("kimi_credential_changed")
    if mode == "renew" and not _secret(_token_fields(before), "refresh_token"):
        raise KimiAuthError("kimi_renewal_required")

    with tempfile.TemporaryDirectory(prefix="teamup-kimi-") as directory:
        stage = Path(directory)
        profile_io._set_owner_only_dacl(stage, is_dir=True)
        target = stage / "credentials" / profile.credential.name
        (stage / "config.toml").write_text("telemetry = false\n", encoding="utf-8")
        device = _read(profile.root, profile.root / "device_id", 128)
        if device:
            (stage / "device_id").write_bytes(device)
        if mode == "renew":
            target.parent.mkdir()
            staged = before
            if force_on_401:
                # The official login command can refresh an expired token in the
                # disposable profile; the native credential remains fenced by CAS.
                staged = json.dumps({**_token_fields(before), "expires_at": 1}).encode("utf-8")
            target.write_bytes(staged)

        def authenticate() -> bytes:
            outcome = launch(stage, region, 60 if mode == "renew" else 300)
            if mode == "renew" and saw_challenge():
                raise KimiAuthError("kimi_renewal_required")
            if cancelled() or outcome.status == "timeout":
                raise KimiAuthError("kimi_renewal_timeout")
            if outcome.status != "exited" or outcome.exit_code != 0:
                raise KimiAuthError("login_process_failed")
            result = _read(stage, target)
            content = _token_fields(result)
            if (not _secret(content, "access_token") or not _secret(content, "refresh_token")
                    or (token_expiry(content) or 0) <= time.time()):
                raise KimiAuthError("kimi_credential_unverified")
            return result

        def publish(commit, result: bytes) -> bool:
            if managed_profile(home) != profile:
                raise KimiAuthError("kimi_switch_conflict")
            if _token_fields(before) == _token_fields(result):
                return False
            if cancelled():
                raise KimiAuthError("kimi_renewal_timeout")
            commit(result)
            return True

        if mode == "renew":
            # Fence out concurrent native writers while a rotating token is in use.
            with _credential_transaction(profile, before, timeout_ms=75000) as commit:
                return publish(commit, authenticate())
        result = authenticate()
        with _credential_transaction(profile, before, timeout_ms=10000) as commit:
            return publish(commit, result)
