"""Read-only external notification sinks for Feishu webhooks and Windows Toast (BE-06)."""
from __future__ import annotations

import base64
from collections.abc import Callable
import ctypes
import inspect
import json
import math
import os
import re
import subprocess
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.sax.saxutils import escape as xml_escape

ALLOWED_FEISHU_HOSTS: frozenset[str] = frozenset({"open.feishu.cn", "open.larksuite.com"})
FEISHU_HOOK_PREFIX = "/open-apis/bot/v2/hook/"
_HOOK_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_TASK_REF_RE = re.compile(r"^TASK-[A-F0-9]{8}$")
MAX_WEBHOOK_URL_LEN = 512
MAX_TITLE_PREFIX_LEN = 64
MAX_CARD_TITLE_LEN = 120
MAX_CARD_BODY_LEN = 500


def _strip_control_chars(value: str) -> str:
    return "".join(ch for ch in value if ord(ch) >= 32 and ord(ch) != 127)


def _redact_task_ref(raw_ref: object) -> str:
    if not isinstance(raw_ref, str):
        return ""
    cleaned = _strip_control_chars(raw_ref).strip()
    if not cleaned:
        return ""
    if _TASK_REF_RE.fullmatch(cleaned):
        return cleaned
    return "[REDACTED]"


def _extract_card_fields(card: object) -> tuple[str, str, str, str] | None:
    if not isinstance(card, dict):
        return None
    kind = card.get("kind")
    title = card.get("title")
    body = card.get("body")
    task_ref = card.get("taskRef", "")
    if not isinstance(kind, str) or not kind.strip():
        return None
    if not isinstance(title, str) or not isinstance(body, str) or not isinstance(task_ref, str):
        return None
    clean_kind = _strip_control_chars(kind).strip()
    clean_title = _strip_control_chars(title).strip()[:MAX_CARD_TITLE_LEN]
    clean_body = _strip_control_chars(body).strip()[:MAX_CARD_BODY_LEN]
    if not clean_kind or not clean_title or not clean_body:
        return None
    return clean_kind, clean_title, clean_body, _redact_task_ref(task_ref)


class NotificationThrottle:
    """Thread-safe cooldown deduplicator keyed by (kind, taskRef)."""

    def __init__(
        self,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            isinstance(cooldown_seconds, bool)
            or not isinstance(cooldown_seconds, (int, float))
            or not math.isfinite(cooldown_seconds)
            or cooldown_seconds < 0
        ):
            raise ValueError("cooldown_seconds_must_be_non_negative_finite")
        if not callable(clock):
            raise ValueError("clock_must_be_callable")
        self._cooldown = float(cooldown_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._last_sent: dict[tuple[str, str], float] = {}

    def allow(self, kind: str, task_ref: str) -> bool:
        key = (str(kind), str(task_ref))
        now = float(self._clock())
        with self._lock:
            if self._cooldown == 0.0:
                self._last_sent[key] = now
                return True
            prev = self._last_sent.get(key)
            if prev is not None and (now - prev) < self._cooldown:
                return False
            self._last_sent[key] = now
            if len(self._last_sent) > 4096:
                cutoff = now - self._cooldown
                stale = [k for k, ts in self._last_sent.items() if ts <= cutoff]
                for k in stale:
                    del self._last_sent[k]
            return True


def validate_feishu_webhook_url(url: str) -> str:
    """Validate and normalize an official HTTPS Feishu/Lark webhook URL."""
    if not isinstance(url, str):
        raise ValueError("webhook_url_must_be_str")
    if not url or len(url) > MAX_WEBHOOK_URL_LEN:
        raise ValueError("webhook_url_invalid_length")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in url):
        raise ValueError("webhook_url_contains_whitespace_or_control_chars")
    cleaned = url
    if "\\" in cleaned:
        raise ValueError("webhook_url_backslash_forbidden")

    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("webhook_url_must_use_https")
    if not parsed.netloc or "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ValueError("webhook_url_userinfo_forbidden")
    if "[" in parsed.netloc or "]" in parsed.netloc:
        raise ValueError("webhook_url_ip_literal_forbidden")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("webhook_url_invalid_port") from exc
    if port is not None and port != 443:
        raise ValueError("webhook_url_non_default_port_forbidden")
    if parsed.netloc.endswith(":"):
        raise ValueError("webhook_url_invalid_port")

    hostname = (parsed.hostname or "").lower()
    if hostname not in ALLOWED_FEISHU_HOSTS:
        raise ValueError("webhook_url_host_not_allowed")

    if parsed.query or parsed.fragment or ";" in parsed.path:
        raise ValueError("webhook_url_query_or_fragment_forbidden")
    if not parsed.path.startswith(FEISHU_HOOK_PREFIX):
        raise ValueError("webhook_url_invalid_hook_path")

    hook_token = parsed.path[len(FEISHU_HOOK_PREFIX) :]
    if hook_token in (".", "..") or not _HOOK_TOKEN_RE.fullmatch(hook_token):
        raise ValueError("webhook_url_invalid_hook_token")

    return f"https://{hostname}{parsed.path}"


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise URLError("redirects_forbidden")


def _default_feishu_sender(url: str, payload: dict, timeout: float) -> bool:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    opener = build_opener(_NoRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        if not (200 <= int(status) < 300):
            return False
        raw_body = resp.read(4096)
    if raw_body:
        try:
            body_obj = json.loads(raw_body.decode("utf-8", errors="replace"))
        except ValueError:
            return True
        if isinstance(body_obj, dict) and "code" in body_obj and body_obj["code"] != 0:
            return False
    return True


def _invoke_sender(sender: Callable, url: str, payload: dict, timeout: float) -> object:
    try:
        sig = inspect.signature(sender)
        params = list(sig.parameters.values())
        accepts_var = any(p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD) for p in params)
        if accepts_var or len(params) >= 3:
            return sender(url, payload, timeout=timeout) if any(p.name == "timeout" for p in params) else sender(url, payload, timeout)
        return sender(url, payload)
    except (TypeError, ValueError):
        return sender(url, payload, timeout)


def build_feishu_sink(
    webhook_url: str,
    *,
    timeout: float = 3.0,
    throttle: NotificationThrottle | None = None,
    _sender: Callable | None = None,
) -> Callable[[dict[str, str]], bool]:
    """Build a read-only Feishu webhook sink compatible with im_notify.deliver_notification."""
    safe_url = validate_feishu_webhook_url(webhook_url)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("timeout_must_be_positive_finite")
    if throttle is not None and not isinstance(throttle, NotificationThrottle):
        raise ValueError("throttle_must_be_NotificationThrottle")
    if _sender is not None and not callable(_sender):
        raise ValueError("_sender_must_be_callable")

    sender = _sender or _default_feishu_sender

    def _sink(card: dict[str, str]) -> bool:
        fields = _extract_card_fields(card)
        if fields is None:
            return False
        kind, title, body, task_ref = fields
        if throttle is not None and not throttle.allow(kind, task_ref):
            return False

        body_text = f"{body}\n任务编号：{task_ref}" if task_ref else body
        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {"tag": "plain_text", "content": body_text},
                    }
                ],
            },
        }
        try:
            result = _invoke_sender(sender, safe_url, payload, float(timeout))
            return result is not False
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, Exception):
            return False

    return _sink


def _is_interactive_windows_desktop() -> bool:
    if os.name != "nt":
        return False
    if os.environ.get("TEAMUP_HEADLESS") == "1":
        return False
    try:
        user32 = ctypes.windll.user32
        hwinsta = user32.GetProcessWindowStation()
        if not hwinsta:
            return False
        # UOI_FLAGS = 1; USEROBJECTFLAGS has (fInherit, fReserved, dwFlags); WSF_VISIBLE = 0x1
        buf = (ctypes.c_uint32 * 3)()
        needed = ctypes.c_uint32(0)
        ok = user32.GetUserObjectInformationW(hwinsta, 1, ctypes.byref(buf), ctypes.sizeof(buf), ctypes.byref(needed))
        if not ok:
            return False
        return bool(buf[2] & 0x1)
    except Exception:
        return False


def _default_toast_runner(title: str, body: str, toast_xml: str) -> bool:
    if not _is_interactive_windows_desktop():
        return False
    encoded_xml = base64.b64encode(toast_xml.encode("utf-8")).decode("ascii")
    ps_script = (
        "$ErrorActionPreference='Stop';"
        "$xmlText=[System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($env:TEAMUP_TOAST_XML_B64));"
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
        "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument;"
        "$doc.LoadXml($xmlText);"
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $doc;"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Team up').Show($toast)"
    )
    env = dict(os.environ, TEAMUP_TOAST_XML_B64=encoded_xml)
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
        env=env,
        capture_output=True,
        timeout=5.0,
        check=False,
    )
    return proc.returncode == 0


def build_toast_sink(
    title_prefix: str = "Team up",
    *,
    throttle: NotificationThrottle | None = None,
    _runner: Callable[[str, str, str], object] | None = None,
) -> Callable[[dict[str, str]], bool]:
    """Build a Windows Toast desktop sink compatible with im_notify.deliver_notification."""
    if not isinstance(title_prefix, str):
        raise ValueError("title_prefix_must_be_str")
    clean_prefix = _strip_control_chars(title_prefix).strip()
    if not clean_prefix or len(clean_prefix) > MAX_TITLE_PREFIX_LEN:
        raise ValueError("title_prefix_invalid")
    if throttle is not None and not isinstance(throttle, NotificationThrottle):
        raise ValueError("throttle_must_be_NotificationThrottle")
    if _runner is not None and not callable(_runner):
        raise ValueError("_runner_must_be_callable")

    runner = _runner or _default_toast_runner

    def _sink(card: dict[str, str]) -> bool:
        fields = _extract_card_fields(card)
        if fields is None:
            return False
        kind, title, body, task_ref = fields
        if throttle is not None and not throttle.allow(kind, task_ref):
            return False

        toast_title = f"{clean_prefix} · {title}"
        toast_body = f"{body} ({task_ref})" if task_ref else body
        escaped_title = xml_escape(toast_title, {"'": "&apos;", '"': "&quot;"})
        escaped_body = xml_escape(toast_body, {"'": "&apos;", '"': "&quot;"})
        toast_xml = (
            "<toast>"
            "<visual><binding template=\"ToastGeneric\">"
            f"<text>{escaped_title}</text>"
            f"<text>{escaped_body}</text>"
            "</binding></visual>"
            "</toast>"
        )
        try:
            result = runner(toast_title, toast_body, toast_xml)
            return result is not False
        except Exception:
            return False

    return _sink
