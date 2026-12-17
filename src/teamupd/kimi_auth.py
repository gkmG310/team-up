"""Managed Kimi Code credential renewal backed by the official local CLI.

Only the validated device-flow challenge is ever exposed to the browser. Raw CLI
output is parsed line-by-line and never retained or returned.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from trisession import headless_job
from trisession import kimi_renewal

from . import adapters as _adapters

KimiAuthError = kimi_renewal.KimiAuthError

_KIMI_LOGIN_ERRORS: dict[str, str] = {
    "kimi_renewal_required": "当前凭据无法静默续期，请确认后换号或强制重登。",
    "kimi_renewal_timeout": "授权程序已超时。请重新发起。",
    "kimi_credential_unverified": "Kimi CLI 尚未写入可验证的新凭据。",
    "kimi_credential_commit_unavailable": "系统未能安全更新 Kimi 凭据，请在官方 Kimi Code 完成操作。",
    "kimi_region_mismatch": "地区与 Kimi Code 当前官方配置不一致，请先在官方客户端切换地区。",
    "kimi_credential_changed": "Kimi 凭据已更新，刷新额度后再核对。",
    "kimi_switch_conflict": "授权期间 Kimi Code 凭据或配置发生变化，请重新确认后重试。",
    "credential_dialog_unavailable": "暂时无法打开授权，请刷新后重试。",
}

_LOGIN_RECEIPT_RE = re.compile(r"login-[a-f0-9]{24}")
_CONFIRM_NONCE_RE = re.compile(r"confirm-[0-9a-f]{32}")
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
_LOGIN_FIELDS = ("loginReceipt", "role", "poolId", "mode", "region", "pollExpiresAt")
_LOGIN_REQUEST_FIELDS = frozenset({"role", "poolId", "region", "mode", "confirmation"})

# Keep only OS/runtime essentials for the official CLI. Daemon secrets,
# NODE_OPTIONS and provider overrides must never reach the child process.
_SAFE_ENV_NAMES = frozenset({
    "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "COMSPEC",
    "USERPROFILE", "USERNAME", "USERDOMAIN", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "TEMP", "TMP", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
})


def _login_failure(role: str, config_error: bool = False) -> dict[str, str]:
    if role == "kimicode" and config_error:
        return {
            "errorCode": "kimi_config_invalid",
            "errorMessage": "Kimi Code 本机配置校验失败，请运行 kimi doctor config 检查配置后重试。",
        }
    return {
        "errorCode": "login_process_failed",
        "errorMessage": "授权程序未成功完成，请检查宿主登录状态后重试。",
    }


def run_headless_process(*args: Any, **kwargs: Any) -> Any:
    """Delegating wrapper so tests can patch either this module or trisession.headless_job."""
    return headless_job.run_headless_process(*args, **kwargs)


def get_registry() -> Any:
    return _adapters.get_registry()


class LoginCapture:
    """Bound memory and parse only known Kimi device-login labels."""

    _LINE_LIMIT = 16384
    _CODE = re.compile(
        r"^\s*(?:If the browser did not open, paste the URL above and )?enter code:\s*([A-Z0-9-]{4,24})\s*$"
    )
    _URL = re.compile(r"^\s*Opening browser for Kimi device login:\s*(\S+)\s*$")

    def __init__(self, child: Any = None) -> None:
        self._lock = threading.Lock()
        self._code: str | None = None
        self._url: str | None = None
        self._url_code: str | None = None
        self._config_error = False
        self._challenge = False
        self._partial: dict[str, bytes | None] = {}
        self._threads: list[threading.Thread] = []
        for label, stream in () if child is None else (("stdout", child.stdout), ("stderr", child.stderr)):
            if stream is not None:
                thread = threading.Thread(target=self._drain, args=(label, stream), daemon=True)
                self._threads.append(thread)
                thread.start()

    @staticmethod
    def _safe_url(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        try:
            parts = urlsplit(value)
            if (
                parts.scheme != "https"
                or parts.netloc not in ("kimi.com", "kimi.ai", "www.kimi.com", "www.kimi.ai")
                or parts.path not in ("/code", "/device", "/oauth/device", "/code/device", "/code/authorize_device")
                or parts.query
                or parts.fragment
                or parts.username is not None
                or parts.password is not None
                or parts.port is not None
                or value != parts.geturl()
            ):
                return None
            return value
        except ValueError:
            return None

    @classmethod
    def _parse_url(cls, value: str) -> tuple[str | None, str | None]:
        try:
            parts = urlsplit(value)
            if parts.fragment:
                return None, None
            clean = parts._replace(query="").geturl()
            if not cls._safe_url(clean):
                return None, None
            if not parts.query:
                return clean, None
            fields = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
            if (
                len(fields) != 1
                or fields[0][0] != "user_code"
                or not re.fullmatch(r"[A-Z0-9-]{4,24}", fields[0][1])
            ):
                return None, None
            # Never return even the validated short code inside the URL.
            return clean, fields[0][1]
        except ValueError:
            return None, None

    def _parse(self, raw: bytes) -> None:
        text = raw.decode("utf-8", "replace").rstrip("\r")
        code = self._CODE.fullmatch(text)
        url = self._URL.fullmatch(text)
        lower = text.lower()
        with self._lock:
            if code or url:
                self._challenge = True
            if code and code.group(1) == code.group(1).upper():
                self._code = code.group(1)
            if url:
                self._url, self._url_code = self._parse_url(url.group(1))
            if "invalid configuration" in lower or (
                "config.toml" in lower and any(word in lower for word in ("invalid", "error", "failed"))
            ):
                self._config_error = True

    def feed(self, label: str, chunk: bytes) -> None:
        line = self._partial.get(label, b"")
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            if line is not None:
                line = line + part if len(line) + len(part) <= self._LINE_LIMIT else None
            if index < len(parts) - 1:
                if line:
                    self._parse(line)
                line = b""
        self._partial[label] = line

    def saw_challenge(self) -> bool:
        with self._lock:
            return self._challenge

    def _drain(self, label: str, stream: Any) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                self.feed(label, chunk)
            self.feed(label, b"\n")
        except (OSError, ValueError, TypeError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def snapshot(self, *, finished: bool = False) -> tuple[str | None, str | None, bool]:
        if finished:
            for thread in self._threads:
                thread.join(timeout=0.2)
        with self._lock:
            url = self._url if self._url_code is None or self._url_code == self._code else None
            return self._code, url, self._config_error


# Backwards-compatible private alias used by older callers/tests.
_LoginCapture = LoginCapture


def kimi_device_challenge(capture: LoginCapture, region: str) -> tuple[str | None, str | None]:
    code, url, _ = capture.snapshot()
    if region == "global":
        domains = ("kimi.ai", "www.kimi.ai")
    elif region == "mainland-cn":
        domains = ("kimi.com", "www.kimi.com")
    else:
        return None, None
    if code and url and urlsplit(url).netloc in domains:
        return code, url
    return None, None


def _is_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX_RE.fullmatch(value))


def _pool_field(pool: Any, name: str) -> Any:
    if isinstance(pool, Mapping):
        return pool.get(name)
    return getattr(pool, name, None)


class KimiRenewalManager:
    """Owns the single active managed Kimi login receipt and background task."""

    def __init__(
        self,
        home_dir: Path | str | None = None,
        cc_switch_dir: Path | str | None = None,
        cli_resolver: Callable[[], Any] | None = None,
        refresh_quota_fn: Callable[[], Any] | None = None,
        open_browser: Callable[[str], Any] | None = None,
        run_login_fn: Callable[..., Any] | None = None,
        platform_supported: Any = None,
    ) -> None:
        self.home_dir = Path(home_dir).expanduser() if home_dir is not None else Path.home()
        self._explicit_cc_switch_dir = cc_switch_dir is not None
        self.cc_switch_dir = (
            Path(cc_switch_dir).expanduser() if cc_switch_dir is not None else self.home_dir / ".cc-switch"
        )
        self.cli_resolver = cli_resolver if cli_resolver is not None else self._default_cli_resolver
        self.refresh_quota_fn = refresh_quota_fn
        self.open_browser = open_browser if open_browser is not None else self._default_open_browser
        if run_login_fn is not None:
            self.run_login_fn = run_login_fn
        else:
            def _default_run_login(*args: Any, **kwargs: Any) -> Any:
                return kimi_renewal.run_login(*args, **kwargs)

            self.run_login_fn = _default_run_login
        self.platform_supported = (os.name == "nt") if platform_supported is None else platform_supported
        self._lock = threading.RLock()
        self._auto_lock = threading.Lock()
        self._login: dict[str, Any] = {}
        self._confirmation: dict[str, Any] = {}
        self._auto_last_attempt = -float("inf")
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None

    @staticmethod
    def _default_cli_resolver() -> str:
        adapter = get_registry().get("kimicode")
        if adapter is None:
            return ""
        found = adapter.discover_exe()
        if isinstance(found, (tuple, list)):
            return str(found[0] or "") if found else ""
        return str(found or "")

    @staticmethod
    def _default_open_browser(url: str) -> None:
        if os.name == "nt" and hasattr(os, "startfile"):
            os.startfile(url)  # type: ignore[attr-defined]
            return
        import webbrowser

        webbrowser.open(url)

    def capability_status(self) -> dict[str, Any]:
        return {
            "wired": True,
            "supported": bool(self.platform_supported),
            "modes": ["renew", "switch"],
            "source": "local_kimi_cli",
        }

    def _safe_env(self) -> dict[str, str]:
        return {
            k: v
            for k, v in os.environ.items()
            if k.upper() in _SAFE_ENV_NAMES and isinstance(v, str)
        }

    def _managed_available(self) -> bool:
        """Check cc-switch's dismissed list without requiring the directory to exist."""
        dirs = (
            (self.cc_switch_dir,)
            if self._explicit_cc_switch_dir
            else (
                self.home_dir / ".cc-switch",
                self.home_dir / "AppData" / "Roaming" / "cc-switch",
                self.home_dir / ".config" / "cc-switch",
            )
        )
        for base in dirs:
            path = base / "kimi_accounts.json"
            try:
                st = path.stat(follow_symlinks=False)
                if not path.is_file() or st.st_size > 1024 * 1024:
                    continue
                raw = path.read_bytes()
                if len(raw) > 1024 * 1024:
                    continue
                data = json.loads(raw.decode("utf-8-sig"))
            except (OSError, ValueError, UnicodeError):
                continue
            if not isinstance(data, Mapping):
                continue
            dismissed = data.get("dismissed")
            if isinstance(dismissed, (Mapping, list)) and kimi_renewal.MANAGED_ACCOUNT in dismissed:
                return False
        return True

    def _resolve_cli_exe(self) -> str:
        try:
            found = self.cli_resolver()
        except Exception as exc:
            raise KimiAuthError("credential_dialog_unavailable") from exc
        if isinstance(found, (tuple, list)):
            found = found[0] if found else ""
        if isinstance(found, Path):
            found = str(found)
        if not isinstance(found, str) or not found.strip():
            raise KimiAuthError("credential_dialog_unavailable")
        resolved = found.strip()
        if resolved.startswith(("\\\\", "//")):
            raise KimiAuthError("credential_dialog_unavailable")
        exe_path = Path(resolved)
        if not exe_path.is_absolute():
            raise KimiAuthError("credential_dialog_unavailable")
        if self.cli_resolver == self._default_cli_resolver and not exe_path.is_file():
            raise KimiAuthError("credential_dialog_unavailable")
        return resolved

    def _run_managed_kimi_login(
        self,
        region: str,
        mode: str,
        capture: LoginCapture,
        cancelled: Callable[[], bool],
        *,
        force_on_401: bool = False,
        expected_digest: str | None = None,
    ) -> bool:
        kimi_exe = self._resolve_cli_exe()
        env = self._safe_env()
        cwd = self.home_dir
        try:
            doctor = run_headless_process(
                [kimi_exe, "doctor", "config"],
                cwd,
                env=env,
                timeout=15,
                output_limit=64 * 1024,
                cancelled=cancelled,
            )
        except (FileNotFoundError, headless_job.JobLaunchUnstarted) as exc:
            raise KimiAuthError("credential_dialog_unavailable") from exc
        if cancelled() or doctor.status in ("timeout", "cancelled"):
            raise KimiAuthError("kimi_renewal_timeout")
        if doctor.status != "exited" or doctor.exit_code != 0:
            raise KimiAuthError("kimi_config_invalid")

        opened = False

        def observe(label: str, chunk: bytes) -> None:
            nonlocal opened
            capture.feed(label, chunk)
            if mode == "switch" and not opened:
                code, url = kimi_device_challenge(capture, region)
                if code and url:
                    opened = True
                    open_url = (
                        url + "?" + urlencode({"user_code": code})
                        if urlsplit(url).path == "/code/authorize_device"
                        else url
                    )
                    try:
                        self.open_browser(open_url)
                    except Exception:
                        pass  # The verified URL remains available through polling.

        def launch(stage: Path, _selected_region: str, timeout: float) -> Any:
            login_env = {k: v for k, v in env.items() if k.upper() != "PATH"}
            login_env["PATH"] = ""
            login_env["KIMI_CODE_HOME"] = str(stage)
            try:
                return run_headless_process(
                    [kimi_exe, "login", "--region", region],
                    cwd,
                    env=login_env,
                    timeout=timeout,
                    output_limit=64 * 1024,
                    on_output=observe,
                    cancelled=lambda: cancelled() or (mode == "renew" and capture.saw_challenge()),
                )
            except (FileNotFoundError, headless_job.JobLaunchUnstarted) as exc:
                raise KimiAuthError("credential_dialog_unavailable") from exc

        return self.run_login_fn(
            self.home_dir,
            region=region,
            mode=mode,
            launch=launch,
            cancelled=cancelled,
            saw_challenge=capture.saw_challenge,
            force_on_401=force_on_401,
            expected_digest=expected_digest,
        )

    def _active_description(self, login: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "mode": "renew",
            "poolId": kimi_renewal.POOL_ID,
            "state": "active",
            **{key: login[key] for key in _LOGIN_FIELDS if key in login},
        }

    def _start_managed_kimi_login(
        self,
        region: str,
        mode: str,
        *,
        auto: bool = False,
        force_on_401: bool = False,
        expected_digest: str | None = None,
        observation_current: Callable[[], bool] | None = None,
        observation_guard: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._stop_event.is_set():
                return {"state": "failed", "errorCode": "credential_dialog_unavailable"}
            if auto and callable(observation_current) and not observation_current():
                return {"state": "failed", "errorCode": "observation_superseded"}
            if auto and time.monotonic() < self._confirmation.get("expires", 0.0):
                return {"state": "failed", "errorCode": "credential_confirmation_required"}
            if self._login.get("state") in ("active", "refreshing"):
                if (region, mode) != (self._login.get("region"), self._login.get("mode")):
                    return {"state": "failed", "errorCode": "credential_dialog_busy"}
                return {"state": "active", **{key: self._login[key] for key in _LOGIN_FIELDS}}
            if (
                auto
                and self._login.get("state") == "failed"
                and self._login.get("mode") == "renew"
                and time.monotonic() < float(self._login.get("ended", -float("inf"))) + 60
            ):
                return {"state": "failed", "errorCode": self._login.get("errorCode")}
            if not self.platform_supported:
                return {"state": "failed", "errorCode": "credential_dialog_unavailable"}
            if not self._managed_available():
                return {"state": "failed", "errorCode": "credential_dialog_unavailable"}

            if auto and callable(observation_guard):
                guard_cm = observation_guard()
                use_fallback_check = False
            else:
                guard_cm = nullcontext(True)
                use_fallback_check = bool(auto and callable(observation_current))
            with guard_cm as guard_current:
                if auto and (not guard_current or (use_fallback_check and not observation_current())):
                    return {"state": "failed", "errorCode": "observation_superseded"}
                if not auto:
                    self._confirmation.clear()
                receipt = "login-" + secrets.token_hex(12)
                capture = LoginCapture()
                initial = {
                    "state": "active",
                    "loginReceipt": receipt,
                    "role": "kimicode",
                    "poolId": kimi_renewal.POOL_ID,
                    "mode": mode,
                    "region": region,
                    "pollExpiresAt": int((time.time() + (95 if mode == "renew" else 335)) * 1000),
                }
                self._login.clear()
                self._login.update(initial, capture=capture)

                def run() -> None:
                    try:
                        renewed = self._run_managed_kimi_login(
                            region,
                            mode,
                            capture,
                            self._stop_event.is_set,
                            force_on_401=force_on_401,
                            expected_digest=expected_digest,
                        )
                    except Exception as exc:
                        code = str(exc) if isinstance(exc, kimi_renewal.KimiAuthError) else ""
                        config_error = code == "kimi_config_invalid" or capture.snapshot()[2]
                        result: dict[str, Any] = {
                            "state": "failed",
                            **_login_failure("kimicode", config_error),
                        }
                        if code in _KIMI_LOGIN_ERRORS:
                            result.update(errorCode=code, errorMessage=_KIMI_LOGIN_ERRORS[code])
                    else:
                        with self._lock:
                            if self._login.get("loginReceipt") != receipt:
                                return
                            self._login["state"] = "refreshing"
                        refreshed = False
                        try:
                            if callable(self.refresh_quota_fn):
                                snap = self.refresh_quota_fn()
                                if isinstance(snap, Mapping):
                                    cache = snap.get("cache") if isinstance(snap.get("cache"), Mapping) else {}
                                    pools = snap.get("pools") if isinstance(snap.get("pools"), Mapping) else {}
                                    pool = pools.get(kimi_renewal.POOL_ID, {})
                                    refreshed = (
                                        not cache.get("stale")
                                        and isinstance(pool, Mapping)
                                        and pool.get("status") == "ok"
                                        and bool(pool.get("subPools"))
                                    )
                        except Exception:
                            refreshed = False
                        result = {"state": "completed", "renewed": renewed, "quotaRefreshed": refreshed}
                    with self._lock:
                        if self._login.get("loginReceipt") == receipt:
                            self._login.update(result, ended=time.monotonic())
                            self._login.pop("capture", None)
                        if self._worker_thread is threading.current_thread():
                            self._worker_thread = None

                worker = threading.Thread(target=run, name="teamup-kimi-login", daemon=True)
                self._worker_thread = worker
                worker.start()
                return dict(initial)

    def handle_post(
        self,
        data: Any,
        current_pool: Any = None,
        *,
        rejected_401_digest: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if not isinstance(data, Mapping):
            return 400, {"ok": False, "code": "bad_credential_dialog_request"}
        raw_role = data.get("role")
        if not isinstance(raw_role, str) or not raw_role.strip():
            return 400, {"ok": False, "code": "bad_credential_dialog_request"}
        if raw_role.strip().lower() != "kimicode":
            return 400, {"ok": False, "code": "unsupported_credential_role"}
        if not set(data) <= _LOGIN_REQUEST_FIELDS:
            return 400, {"ok": False, "code": "bad_credential_dialog_request"}
        mode = data.get("mode", "renew")
        if mode not in ("renew", "switch"):
            return 400, {"ok": False, "code": "bad_credential_dialog_request"}
        if "confirmation" in data and mode != "switch":
            return 400, {"ok": False, "code": "bad_credential_dialog_request"}
        if "region" in data and data["region"] not in kimi_renewal.REGIONS:
            return 400, {"ok": False, "code": "bad_credential_dialog_request"}
        if not self.platform_supported:
            return 409, {"ok": False, "code": "credential_dialog_unavailable"}
        if data.get("poolId") != kimi_renewal.POOL_ID or not self._managed_available():
            return 409, {"ok": False, "code": "credential_dialog_unavailable"}
        try:
            profile = kimi_renewal.managed_profile(self.home_dir)
        except Exception as exc:
            code = str(exc) if isinstance(exc, kimi_renewal.KimiAuthError) else ""
            mapped = code if code in (*_KIMI_LOGIN_ERRORS, "kimi_config_invalid") else "credential_dialog_unavailable"
            return 409, {"ok": False, "code": mapped}
        region = profile.region
        if data.get("region", region) != region:
            return 409, {"ok": False, "code": "kimi_region_mismatch"}

        if mode == "switch":
            with self._lock:
                if self._login.get("state") in ("active", "refreshing"):
                    return 409, {"ok": False, "code": "credential_dialog_busy"}
                confirmation = data.get("confirmation")
                scope = (data["poolId"], region)
                now = time.monotonic()
                if confirmation is None:
                    nonce = "confirm-" + secrets.token_hex(16)
                    self._confirmation.update(nonce=nonce, scope=scope, expires=now + 60)
                    return 200, {"ok": True, "state": "confirmation_required", "confirmation": nonce}
                expected_nonce = self._confirmation.get("nonce")
                if (
                    not isinstance(confirmation, str)
                    or not _CONFIRM_NONCE_RE.fullmatch(confirmation)
                    or not isinstance(expected_nonce, str)
                    or not secrets.compare_digest(confirmation, expected_nonce)
                    or scope != self._confirmation.get("scope")
                    or now >= self._confirmation.get("expires", 0)
                ):
                    return 409, {"ok": False, "code": "credential_confirmation_invalid"}
                self._confirmation.clear()
                started = self._start_managed_kimi_login(region, mode)
        else:
            force_kwargs: dict[str, Any] = {}
            note = _pool_field(current_pool, "errorNote")
            if note is None:
                note = _pool_field(current_pool, "note")
            if note == "credential_rejected_401":
                if not _is_sha256_hex(rejected_401_digest):
                    return 409, {"ok": False, "code": "kimi_credential_changed"}
                try:
                    current_digest = kimi_renewal.credential_digest(profile)
                except Exception as exc:
                    code = str(exc) if isinstance(exc, kimi_renewal.KimiAuthError) else ""
                    mapped = code if code in (*_KIMI_LOGIN_ERRORS, "kimi_config_invalid") else "credential_dialog_unavailable"
                    return 409, {"ok": False, "code": mapped}
                if not secrets.compare_digest(current_digest, rejected_401_digest):
                    return 409, {"ok": False, "code": "kimi_credential_changed"}
                force_kwargs = {"force_on_401": True, "expected_digest": rejected_401_digest}
            started = self._start_managed_kimi_login(region, mode, **force_kwargs)

        status = 409 if started.get("state") == "failed" else 202
        payload = {
            "ok": started.get("state") != "failed",
            "code": started.get("errorCode"),
            **started,
        }
        return status, payload

    def handle_get(self, receipt: Any) -> tuple[int, dict[str, Any]]:
        if not isinstance(receipt, str) or not _LOGIN_RECEIPT_RE.fullmatch(receipt):
            return 400, {"ok": False, "code": "bad_credential_dialog_request"}
        with self._lock:
            login = self._login
            stored_receipt = login.get("loginReceipt")
            if not isinstance(stored_receipt, str) or not secrets.compare_digest(stored_receipt, receipt):
                return 404, {"ok": False, "code": "login_receipt_not_found"}
            result = {
                key: value
                for key, value in login.items()
                if key not in ("capture", "ended", "finished")
            }
            raw_state = login.get("state")
            capture = login.get("capture")
            if raw_state in ("active", "refreshing"):
                result["state"] = "active"
                if result.get("mode") == "switch" and raw_state == "active" and capture is not None:
                    user_code, verification_url = kimi_device_challenge(capture, result.get("region", ""))
                    if user_code and verification_url:
                        result.update(userCode=user_code, verificationUrl=verification_url)
            return 200, {"ok": True, **result}

    def peek_status(self) -> dict[str, Any] | None:
        with self._lock:
            login = self._login
            if login.get("mode") != "renew":
                return None
            state = login.get("state")
            if state in ("active", "refreshing"):
                return self._active_description(login)
            if state == "failed" and time.monotonic() < float(login.get("ended", -float("inf"))) + 60:
                failed_payload: dict[str, Any] = {
                    "mode": "renew",
                    "poolId": kimi_renewal.POOL_ID,
                    "state": "failed",
                    "errorCode": login.get("errorCode"),
                }
                if isinstance(login.get("loginReceipt"), str):
                    failed_payload["loginReceipt"] = login["loginReceipt"]
                return failed_payload
            return None

    def maybe_auto_renew(
        self,
        snap: Any,
        *,
        rejected_401_digest: str | None = None,
        observation_current: Callable[[], bool] | None = None,
        observation_guard: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> dict[str, Any] | None:
        if not self.platform_supported:
            return None
        if callable(observation_current) and not observation_current():
            return None
        pools = snap.get("pools") if isinstance(snap, Mapping) else None
        pool = pools.get(kimi_renewal.POOL_ID) if isinstance(pools, Mapping) else None
        if not isinstance(pool, Mapping):
            return None
        if pool.get("reauthRole") != "kimicode" or pool.get("status") != "refresh_pending":
            return None
        try:
            if not self._managed_available():
                return None
            with self._auto_lock:
                if callable(observation_current) and not observation_current():
                    return None
                with self._lock:
                    login = self._login
                    active = login.get("state") in ("active", "refreshing")
                    if active and login.get("mode") == "renew":
                        return self._active_description(login)
                if active or time.monotonic() - self._auto_last_attempt < 90:
                    if not active:
                        with self._lock:
                            if (
                                self._login.get("state") == "failed"
                                and self._login.get("mode") == "renew"
                                and time.monotonic() < float(self._login.get("ended", -float("inf"))) + 60
                            ):
                                failed_payload: dict[str, Any] = {
                                    "mode": "renew",
                                    "poolId": kimi_renewal.POOL_ID,
                                    "state": "failed",
                                    "errorCode": self._login.get("errorCode"),
                                }
                                if isinstance(self._login.get("loginReceipt"), str):
                                    failed_payload["loginReceipt"] = self._login["loginReceipt"]
                                return failed_payload
                    return None
                with self._lock:
                    if time.monotonic() < self._confirmation.get("expires", 0.0):
                        return None
                profile = kimi_renewal.managed_profile(self.home_dir)
                note = pool.get("errorNote") or pool.get("note")
                is_401 = note == "credential_rejected_401"
                if is_401:
                    if not _is_sha256_hex(rejected_401_digest):
                        return None
                    current_digest = kimi_renewal.credential_digest(profile)
                    if not secrets.compare_digest(current_digest, rejected_401_digest):
                        return None
                if callable(observation_current) and not observation_current():
                    return None
                if not kimi_renewal.due_for_renewal(profile, force_on_401=is_401):
                    return {
                        "mode": "renew",
                        "poolId": kimi_renewal.POOL_ID,
                        "state": "failed",
                        "errorCode": "kimi_renewal_required",
                    }
                force: dict[str, Any] = {}
                if is_401:
                    force["force_on_401"] = True
                    force["expected_digest"] = rejected_401_digest
                renewal = self._start_managed_kimi_login(
                    profile.region,
                    "renew",
                    auto=True,
                    observation_current=observation_current,
                    observation_guard=observation_guard,
                    **force,
                )
                if renewal.get("errorCode") in (
                    "credential_confirmation_required",
                    "credential_dialog_busy",
                    "observation_superseded",
                ):
                    return None
                self._auto_last_attempt = time.monotonic()
                return {"mode": "renew", "poolId": kimi_renewal.POOL_ID, **renewal}
        except Exception:
            return {
                "mode": "renew",
                "poolId": kimi_renewal.POOL_ID,
                "state": "failed",
                "errorCode": "credential_dialog_unavailable",
            }

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        with self._lock:
            worker = self._worker_thread
        if worker is not None and worker is not threading.current_thread() and worker.is_alive():
            worker.join(timeout=max(0.0, float(timeout)))
