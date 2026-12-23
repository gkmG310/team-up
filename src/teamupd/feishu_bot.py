"""Feishu (Lark) enterprise self-built app outbound long-connection bot for Team Up v0.8.4.

Pure-stdlib core with an optional dynamic `lark_oapi` transport adapter (zero mandatory heavy deps):
- Strict fail-closed whitelist (`allowedOpenIds` / `allowedChatIds`).
- Event-driven push cards for `ready_to_accept`, `approval_required`, `review_blocked`, `task_failed`
  with mandatory secret/code redaction and `(event_kind, task_ref, attempt/request_id)` deduplication.
- Bidirectional slash commands (`/status`, `/tasks`, `/approve <id>`, `/reject <id>`,
  `/dispatch <project> <prompt>`) and interactive card callbacks with `event_id`/`action_id`
  idempotency, per-actor sliding-window rate limiting, and decoupled callback injection.
"""
from __future__ import annotations

from collections import Counter, OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import importlib
import inspect
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from urllib.parse import quote, urlsplit

if TYPE_CHECKING:
    from .runtime import RuntimeAdapter
    from .scheduler import DispatchScheduler
    from .store import TeamUpStore

try:
    from trisession.readable_diff import redact_secrets_only as _external_redact_secrets
except Exception:  # pragma: no cover - fallback when trisession is absent
    _external_redact_secrets = None

__all__ = [
    "SUBSCRIBED_EVENTS",
    "FeishuBotConfig",
    "FeishuTransport",
    "LarkOapiTransport",
    "FeishuBotService",
    "sanitize_feishu_text",
    "parse_command",
    "build_event_card",
    "build_feishu_callbacks",
    "create_feishu_bot_service",
]

SUBSCRIBED_EVENTS: frozenset[str] = frozenset(
    {"ready_to_accept", "approval_required", "review_blocked", "task_failed", "task_accepted"}
)

_EVENT_META: dict[str, tuple[str, str]] = {
    "ready_to_accept": ("待验收", "green"),
    "approval_required": ("待批准", "orange"),
    "review_blocked": ("审查阻断", "red"),
    "task_failed": ("任务失败", "red"),
    "task_accepted": ("已完成", "blue"),
}

_WORKBENCH_EVENTS = {
    "pending_approval": "approval_required",
    "ready_to_accept": "ready_to_accept",
    "accepted": "task_accepted",
    "failed": "task_failed",
    "review_blocked": "review_blocked",
}

_MAX_DEDUP_ENTRIES = 2048

# Redaction patterns for outbound Feishu payloads (never leak secrets, tokens, cookies, or source code).
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 _-]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_PEM_HEADER_RE = re.compile(r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY-----[^\n]*", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_CODE_FENCE_UNCLOSED_RE = re.compile(r"```[\s\S]*$")
_TOKEN_PREFIX_RE = re.compile(
    r"(?i)\b(?:sk-(?:ant-|proj-|live-|test-)?[a-z0-9_-]{8,}|AIza[0-9A-Za-z_-]{16,}|"
    r"gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{16,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"cli_[A-Za-z0-9_-]{8,})\b"
)
_AUTH_HEADER_RE = re.compile(
    r"""(?im)\b(cookie|set-cookie)['"]?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\r\n]*)"""
)
_AUTH_BEARER_HEADER_RE = re.compile(
    r"""(?i)\b(authorization)['"]?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|(?:bearer|basic|token|digest)\s+[^\s,;}"']+|[^\s,;}"']+)"""
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")
_KV_SECRET_RE = re.compile(
    r"""(?i)([A-Za-z0-9_.-]*(?:api[_-]?key|app[_-]?secret|client[_-]?secret|signing[_-]?secret|webhook[_-]?secret|"""
    r"""jwt[_-]?secret|cli[_-]?token|access[_-]?token|refresh[_-]?token|auth[_-]?token|session[_-]?token|"""
    r"""secret[_-]?key|private[_-]?key|password|passwd|pass|secret|cookie|session|token))"""
    r"""['"]?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,'";}\r\n]+)"""
)
_TS_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.ts\.net$")
_MENTION_PREFIX_RE = re.compile(r"^(?:@_user_\d+\s+|@\S+\s+)+")
_FALLBACK_DEDUP_TTL_SEC = 60.0
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_DISPATCH_PROMPT_LEN = 4000
_PROMPT_UNSAFE_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PROMPT_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)\b(?:api[_-]?key|app[_-]?secret|client[_-]?secret|signing[_-]?secret|webhook[_-]?secret|"""
    r"""jwt[_-]?secret|cli[_-]?token|access[_-]?token|refresh[_-]?token|auth[_-]?token|session[_-]?token|"""
    r"""secret[_-]?key|private[_-]?key|password|passwd|secret|token)"""
    r"""['"]?\s*[:=]\s*(?:"([^"\r\n]{8,})"|'([^'\r\n]{8,})'|([A-Za-z0-9_+/=-]{12,}))"""
)


def _clean_str_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple, set)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        val = str(item or "").strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return tuple(out)


def _normalize_base_url(raw: Any) -> str:
    val = str(raw or "").strip().rstrip("/")
    if not val:
        return ""
    if _CONTROL_CHARS_RE.search(val):
        return ""
    if any(ch in val for ch in (" ", '"', "'", "<", ">", "\\", "?", "#")):
        return ""
    parsed = urlsplit(val)
    if parsed.scheme.lower() != "https":
        return ""
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return ""
    if parsed.query or parsed.fragment:
        return ""
    hostname = (parsed.hostname or "").lower()
    if not hostname or not _TS_HOST_RE.fullmatch(hostname):
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port is not None and not (1 <= int(port) <= 65535):
        return ""
    return val


def sanitize_feishu_text(text: Any, *, max_len: int = 240, first_line_only: bool = False) -> str:
    """Strip code fences, PEM keys, API keys, CLI tokens, cookies, and secret key-value pairs."""
    s = str(text or "")
    if not s:
        return ""
    s = _CODE_FENCE_RE.sub("[CODE_OMITTED]", s)
    s = _CODE_FENCE_UNCLOSED_RE.sub("[CODE_OMITTED]", s)
    s = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", s)
    # Redact unclosed PEM base64 body from BEGIN marker to end of string before header-only strip.
    s = re.sub(r"(?i)-----BEGIN [A-Z0-9 _-]*[\s\S]*$", "[REDACTED_PRIVATE_KEY]", s)
    s = _PEM_HEADER_RE.sub("[REDACTED_PRIVATE_KEY]", s)
    if callable(_external_redact_secrets):
        try:
            s = str(_external_redact_secrets(s))
        except Exception:
            pass
    s = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", s)
    s = _AUTH_BEARER_HEADER_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", s)
    s = _BEARER_RE.sub("Bearer [REDACTED]", s)
    s = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", s)
    s = _TOKEN_PREFIX_RE.sub("[REDACTED_TOKEN]", s)
    if first_line_only:
        lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
        s = lines[0] if lines else ""
    else:
        s = s.strip()
    if max_len > 0 and len(s) > max_len:
        s = s[: max(1, max_len - 1)].rstrip() + "…"
    return s


def _validate_dispatch_prompt(prompt: Any) -> str:
    """Return empty string when prompt is safe to persist verbatim, else a rejection reason."""
    text = str(prompt or "")
    if not text.strip():
        return "empty_prompt"
    if len(text) > _MAX_DISPATCH_PROMPT_LEN:
        return "prompt_too_long"
    if _PROMPT_UNSAFE_CTRL_RE.search(text):
        return "unsafe_control_chars"
    if (
        _PEM_BLOCK_RE.search(text)
        or _PEM_HEADER_RE.search(text)
        or _TOKEN_PREFIX_RE.search(text)
        or _BEARER_RE.search(text)
        or _AUTH_HEADER_RE.search(text)
        or _AUTH_BEARER_HEADER_RE.search(text)
    ):
        return "secret_detected"
    for m in _PROMPT_SECRET_ASSIGN_RE.finditer(text):
        val = m.group(1) or m.group(2) or m.group(3) or ""
        if val.strip().lower() in ("none", "true", "false", "null"):
            continue
        if m.group(3) and not any(ch.isdigit() for ch in val) and not re.fullmatch(r"[0-9a-fA-F]{16,}", val):
            continue
        return "secret_detected"
    return ""


def _accepts_kwarg(func: Any, name: str) -> bool:
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    if name in params and params[name].kind != inspect.Parameter.POSITIONAL_ONLY:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


@dataclass(frozen=True)
class FeishuBotConfig:
    enabled: bool = False
    app_id: str = ""
    app_secret: str = ""
    allowed_open_ids: tuple[str, ...] = ()
    allowed_chat_ids: tuple[str, ...] = ()
    base_url: str = ""
    rate_limit_per_min: int = 20

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any] | None,
        *,
        env: Mapping[str, str] | None = None,
    ) -> FeishuBotConfig:
        src = data if isinstance(data, Mapping) else {}
        env_map = os.environ if env is None else env
        enabled = bool(src.get("enabled", False))
        app_id = str(src.get("appId") or src.get("app_id") or "").strip()
        if not app_id:
            app_id = str(env_map.get("TEAMUP_FEISHU_APP_ID") or "").strip()
        app_secret = str(src.get("appSecret") or src.get("app_secret") or "").strip()
        if not app_secret:
            app_secret = str(env_map.get("TEAMUP_FEISHU_APP_SECRET") or "").strip()
        allowed_open_ids = _clean_str_tuple(src.get("allowedOpenIds") or src.get("allowed_open_ids"))
        allowed_chat_ids = _clean_str_tuple(src.get("allowedChatIds") or src.get("allowed_chat_ids"))
        base_url = _normalize_base_url(src.get("baseUrl") or src.get("base_url") or "")
        raw_rl = src.get("rateLimitPerMin", src.get("rate_limit_per_min", 20))
        if isinstance(raw_rl, bool):
            rl = 20
        else:
            try:
                rl = int(raw_rl)
            except (TypeError, ValueError):
                rl = 20
        rl = max(1, min(600, rl))
        return cls(
            enabled=enabled,
            app_id=app_id,
            app_secret=app_secret,
            allowed_open_ids=allowed_open_ids,
            allowed_chat_ids=allowed_chat_ids,
            base_url=base_url,
            rate_limit_per_min=rl,
        )

    @classmethod
    def load(
        cls,
        data_root: Path | str,
        *,
        env: Mapping[str, str] | None = None,
    ) -> FeishuBotConfig:
        cfg_path = Path(data_root) / "feishu_bot.json"
        raw: dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except Exception:
                raw = {}
        return cls.from_mapping(raw, env=env)

    def save(self, data_root: Path | str) -> Path:
        root = Path(data_root)
        root.mkdir(parents=True, exist_ok=True)
        cfg_path = root / "feishu_bot.json"
        if cfg_path.is_symlink():
            raise ValueError("feishu_bot.json must not be a symlink")
        payload = json.dumps(self.to_dict(include_secret=True), ensure_ascii=False, indent=2).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".feishu_bot.", suffix=".tmp", dir=str(root))
        fd_owned = True
        try:
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                pass
            fp = os.fdopen(fd, "wb")
            fd_owned = False
            with fp:
                fp.write(payload)
                fp.flush()
                try:
                    os.fsync(fp.fileno())
                except OSError:
                    pass
            os.replace(tmp_name, cfg_path)
        except BaseException:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return cfg_path

    def to_dict(self, *, include_secret: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "enabled": self.enabled,
            "appId": self.app_id,
            "allowedOpenIds": list(self.allowed_open_ids),
            "allowedChatIds": list(self.allowed_chat_ids),
            "baseUrl": self.base_url,
            "rateLimitPerMin": self.rate_limit_per_min,
        }
        if include_secret:
            out["appSecret"] = self.app_secret
        return out

    @property
    def has_credentials(self) -> bool:
        return bool(self.app_id and self.app_secret)

    @property
    def has_whitelist(self) -> bool:
        return bool(self.allowed_open_ids or self.allowed_chat_ids)

    def redacted_status(self, *, state: str = "stopped", detail: str = "") -> dict[str, Any]:
        """Return safe status metadata. NEVER exposes `appSecret`."""
        masked_app_id = ""
        if self.app_id:
            masked_app_id = (
                f"{self.app_id[:4]}***{self.app_id[-2:]}"
                if len(self.app_id) > 6
                else "***"
            )
        safe_detail = str(detail or "")
        if self.app_secret:
            safe_detail = safe_detail.replace(self.app_secret, "[REDACTED]")
        return {
            "enabled": self.enabled,
            "state": str(state or "stopped"),
            "detail": sanitize_feishu_text(safe_detail, max_len=200),
            "configured": self.has_credentials,
            "hasAppId": bool(self.app_id),
            "hasAppSecret": bool(self.app_secret),
            "appIdMasked": masked_app_id,
            "whitelistConfigured": self.has_whitelist,
            "allowedOpenIdCount": len(self.allowed_open_ids),
            "allowedChatIdCount": len(self.allowed_chat_ids),
            "baseUrl": self.base_url,
            "rateLimitPerMin": self.rate_limit_per_min,
        }


@runtime_checkable
class FeishuTransport(Protocol):
    def start(
        self,
        *,
        on_message: Callable[[dict[str, Any]], Any],
        on_card_action: Callable[[dict[str, Any]], Any],
    ) -> tuple[bool, str]:
        ...

    def stop(self) -> None:
        ...

    def send_card(
        self,
        target_id: str,
        card: dict[str, Any],
        *,
        receive_id_type: str = "chat_id",
    ) -> tuple[bool, str]:
        ...

    def send_text(
        self,
        target_id: str,
        text: str,
        *,
        receive_id_type: str = "chat_id",
    ) -> tuple[bool, str]:
        ...


class LarkOapiTransport:
    """Optional `lark-oapi` outbound WebSocket long-connection transport.

    Degrades gracefully when `lark_oapi` is not installed or credentials are empty.
    """

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        importer: Callable[[str], Any] = importlib.import_module,
    ) -> None:
        self._app_id = str(app_id or "").strip()
        self._app_secret = str(app_secret or "").strip()
        self._importer = importer
        self._lark: Any = None
        self._api_client: Any = None
        self._ws_client: Any = None
        self._ws_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._last_error: str = ""

    def _load_sdk(self) -> tuple[Any | None, str]:
        if not self._app_id or not self._app_secret:
            return None, "missing_credentials"
        if self._lark is not None:
            return self._lark, "ok"
        try:
            self._lark = self._importer("lark_oapi")
            return self._lark, "ok"
        except ImportError:
            return None, "dependency_missing"
        except Exception as exc:
            return None, f"sdk_import_error:{type(exc).__name__}"

    def start(
        self,
        *,
        on_message: Callable[[dict[str, Any]], Any],
        on_card_action: Callable[[dict[str, Any]], Any],
        on_failure: Callable[[str], Any] | None = None,
        on_exit: Callable[[str], Any] | None = None,
    ) -> tuple[bool, str]:
        lark, reason = self._load_sdk()
        if lark is None:
            return False, reason
        del on_exit
        with self._lock:
            self._last_error = ""
            if (
                self._ws_thread is not None
                and self._ws_thread.is_alive()
                and not self._stop_event.is_set()
            ):
                return True, "already_running"
            run_stop_event = threading.Event()
            self._stop_event = run_stop_event
            try:
                self._api_client = (
                    lark.Client.builder()
                    .app_id(self._app_id)
                    .app_secret(self._app_secret)
                    .build()
                )
                builder = lark.EventDispatcherHandler.builder("", "")
                if hasattr(builder, "register_p2_im_message_receive_v1"):
                    builder = builder.register_p2_im_message_receive_v1(
                        lambda evt: on_message(self._extract_message_event(evt))
                    )
                if hasattr(builder, "register_p2_card_action_trigger"):
                    builder = builder.register_p2_card_action_trigger(
                        lambda evt: on_card_action(self._extract_card_event(evt))
                    )
                handler = builder.build()
                ws_client = lark.ws.Client(
                    self._app_id,
                    self._app_secret,
                    event_handler=handler,
                )
                self._ws_client = ws_client
                self._ws_thread = threading.Thread(
                    target=self._run_ws_loop,
                    args=(ws_client, run_stop_event, on_failure),
                    name="teamup-feishu-ws",
                    daemon=True,
                )
                self._ws_thread.start()
                return True, "started"
            except Exception as exc:
                return False, f"transport_start_failed:{type(exc).__name__}"

    def _run_ws_loop(
        self,
        ws: Any,
        stop_ev: threading.Event,
        on_failure: Callable[[str], Any] | None,
    ) -> None:
        if ws is None:
            return
        try:
            ws.start()
        except Exception as exc:
            if not stop_ev.is_set():
                err = f"ws_loop_failed:{type(exc).__name__}"
                self._last_error = err
                if callable(on_failure):
                    try:
                        on_failure(err)
                    except Exception:
                        pass

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            ws = self._ws_client
            self._ws_client = None
            if ws is not None and hasattr(ws, "stop"):
                try:
                    ws.stop()
                except Exception:
                    pass

    def _send_im_message(
        self,
        target_id: str,
        msg_type: str,
        content_json: str,
        *,
        receive_id_type: str = "chat_id",
    ) -> tuple[bool, str]:
        lark, reason = self._load_sdk()
        if lark is None:
            return False, reason
        if self._api_client is None:
            try:
                self._api_client = (
                    lark.Client.builder()
                    .app_id(self._app_id)
                    .app_secret(self._app_secret)
                    .build()
                )
            except Exception as exc:
                return False, f"client_init_failed:{type(exc).__name__}"
        try:
            im_v1 = self._importer("lark_oapi.api.im.v1")
            req = (
                im_v1.CreateMessageRequest.builder()
                .receive_id_type(receive_id_type)
                .request_body(
                    im_v1.CreateMessageRequestBody.builder()
                    .receive_id(target_id)
                    .msg_type(msg_type)
                    .content(content_json)
                    .build()
                )
                .build()
            )
            resp = self._api_client.im.v1.message.create(req)
            if callable(getattr(resp, "success", None)) and resp.success():
                return True, "sent"
            code = getattr(resp, "code", "unknown")
            return False, f"feishu_api_error:{code}"
        except Exception as exc:
            return False, f"send_failed:{type(exc).__name__}"

    def send_card(
        self,
        target_id: str,
        card: dict[str, Any],
        *,
        receive_id_type: str = "chat_id",
    ) -> tuple[bool, str]:
        return self._send_im_message(
            target_id,
            "interactive",
            json.dumps(card, ensure_ascii=False),
            receive_id_type=receive_id_type,
        )

    def send_text(
        self,
        target_id: str,
        text: str,
        *,
        receive_id_type: str = "chat_id",
    ) -> tuple[bool, str]:
        return self._send_im_message(
            target_id,
            "text",
            json.dumps({"text": text}, ensure_ascii=False),
            receive_id_type=receive_id_type,
        )

    @staticmethod
    def _extract_message_event(evt: Any) -> dict[str, Any]:
        header = getattr(evt, "header", None)
        body = getattr(evt, "event", None)
        sender = getattr(body, "sender", None)
        sender_id = getattr(sender, "sender_id", None)
        msg = getattr(body, "message", None)
        raw_content = str(getattr(msg, "content", "") or "")
        text = raw_content
        try:
            parsed = json.loads(raw_content)
            if isinstance(parsed, dict) and "text" in parsed:
                text = str(parsed["text"])
        except Exception:
            pass
        return {
            "event_id": str(getattr(header, "event_id", "") or ""),
            "message_id": str(getattr(msg, "message_id", "") or ""),
            "open_id": str(getattr(sender_id, "open_id", "") or ""),
            "chat_id": str(getattr(msg, "chat_id", "") or ""),
            "text": text,
        }

    @staticmethod
    def _extract_card_event(evt: Any) -> dict[str, Any]:
        header = getattr(evt, "header", None)
        body = getattr(evt, "event", None)
        operator = getattr(body, "operator", None)
        ctx = getattr(body, "context", None)
        action_obj = getattr(body, "action", None)
        value = getattr(action_obj, "value", None)
        val_dict = value if isinstance(value, dict) else {}
        return {
            "event_id": str(getattr(header, "event_id", "") or ""),
            "action_id": str(val_dict.get("actionId") or getattr(body, "token", "") or ""),
            "open_id": str(getattr(operator, "open_id", "") or ""),
            "chat_id": str(getattr(ctx, "open_chat_id", "") or ""),
            "action": str(val_dict.get("action") or ""),
            "target_id": str(val_dict.get("targetId") or ""),
            "task_ref": str(val_dict.get("taskRef") or ""),
        }


def parse_command(raw_text: str) -> dict[str, Any] | None:
    """Parse supported Team Up slash commands: /status, /tasks, /approve, /reject, /dispatch."""
    text = _MENTION_PREFIX_RE.sub("", str(raw_text or "").strip()).strip()
    if not text.startswith("/"):
        return None
    parts = text.split(None, 2)
    cmd = parts[0].lower()
    if cmd == "/status":
        return {"command": "status"}
    if cmd == "/tasks":
        return {"command": "tasks"}
    if cmd in ("/approve", "/reject"):
        if len(parts) < 2 or not parts[1].strip():
            return {"command": cmd[1:], "error": f"missing_id:{cmd}"}
        return {"command": cmd[1:], "target_id": parts[1].strip()}
    if cmd == "/dispatch":
        if len(parts) < 3 or not parts[1].strip() or not parts[2].strip():
            return {"command": "dispatch", "error": "usage:/dispatch <project> <prompt>"}
        return {
            "command": "dispatch",
            "project": parts[1].strip(),
            "prompt": parts[2].strip(),
        }
    return {"command": "unknown", "raw": cmd}


_HUMAN_CONCLUSION: dict[str, str] = {
    "ready_to_accept": "全部执行与检查已完成，待确认合并",
    "task_accepted": "已验收合入完成",
    "review_blocked": "复核发现阻断项，已暂停自动合入",
    "task_failed": "任务执行失败，请查看异常原因",
    "approval_required": "等待你确认后继续执行",
}

_RAW_STATUS_ENUMS = (
    "ready_to_accept", "task_accepted", "review_blocked", "task_failed",
    "approval_required", "pending_approval", "accepted", "collect_ready",
    "failed", "cancelled", "running", "workbench_sync",
    "in_progress", "queued", "verifying", "blocked_failed",
    "passed", "approved", "rejected", "completed",
)
_RAW_STATUS_TEXT_RE = re.compile(
    r"^(?:\*\*)?(?:任务|当前)?(?:状态|status)?\s*(?:已?更新为|已?变更为|已?切换为|变为)?\s*[:：=]?\s*"
    r"[`'\"]?(" + "|".join(_RAW_STATUS_ENUMS) + r")[`'\"]?\s*(?:\*\*)?\s*[。.!！]?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _FeishuEvent:
    kind: str
    task_ref: str
    status: str
    request_id: str
    round_key: str
    title: str
    conclusion: str
    project_name: str = ""
    goal_summary: str = ""
    approval_mode: str = ""
    participants_summary: str = ""


def _format_participants_summary(raw: Any) -> str:
    if type(raw) in (str, int):
        return str(raw).strip()
    if not isinstance(raw, Mapping):
        return ""
    roles_raw = raw.get("roles") or raw.get("participants") or raw.get("assistants") or []
    roles: list[str] = []
    if isinstance(roles_raw, (list, tuple)):
        for item in roles_raw:
            name = str(item or "").strip()
            if name and name not in roles:
                roles.append(name)
    parts: list[str] = []
    if roles:
        parts.append("参与助手：" + "、".join(roles))
    passed = raw.get("passed", raw.get("passedCount"))
    total = raw.get("total", raw.get("totalCards"))
    if type(passed) is int and type(total) is int and total > 0:
        parts.append(f"完成卡数：{passed}/{total}")
    files = raw.get("files", raw.get("fileCount", raw.get("changedFileCount")))
    adds = raw.get("additions", raw.get("add", 0))
    dels = raw.get("deletions", raw.get("del", 0))
    if type(files) is int and files > 0:
        parts.append(f"改动 {files} 个文件（+{int(adds or 0)}/-{int(dels or 0)}）")
    return "；".join(parts)


def _normalize_event(event: Mapping[str, Any]) -> _FeishuEvent:
    meta = event.get("meta")
    sources = (event, meta) if isinstance(meta, Mapping) else (event,)

    def field(*names: str) -> str:
        for name in names:
            for source in sources:
                value = source.get(name)
                if type(value) in (str, int) and str(value).strip():
                    return str(value).strip()
        return ""

    raw_participants: Any = None
    for source in sources:
        if source.get("participantsSummary") is not None:
            raw_participants = source.get("participantsSummary")
            break

    raw_kind = field("kind", "event", "type").lower()
    status = field("status").lower()
    kind = raw_kind
    if raw_kind == "workbench_sync" or (raw_kind == "lead_plan" and status == "pending_approval"):
        kind = _WORKBENCH_EVENTS.get(status, "")
    if raw_kind == "workbench_sync" and field("autoAcceptError"):
        kind = "ready_to_accept"
    elif raw_kind == "artifact_accepted" or (raw_kind == "approval_decided" and status == "accepted") or raw_kind == "accepted":
        kind = "task_accepted"
    task_ref = field("taskRef", "task_ref", "taskId", "task_id", "runId")
    request_id = field("requestId", "request_id", "approvalId")
    round_fields = (request_id, field("issueVersion"), field("roundSeq"), field("attempt"), field("reviewId"))
    round_key = ""
    if any(round_fields):
        round_key = json.dumps(round_fields, ensure_ascii=False)
    elif kind == "task_accepted":
        round_key = "accepted"
    elif kind in ("ready_to_accept", "task_failed", "review_blocked"):
        # The store emits one event per status transition and retries get a new sequence.
        seq = field("seq", "id")
        if seq:
            round_key = f"transition:{seq}"

    return _FeishuEvent(
        kind, task_ref, status, request_id, round_key, field("title", "runTitle"),
        field("conclusion", "summary", "reason", "message", "text"),
        project_name=field("projectName", "project_name", "projectTitle"),
        goal_summary=field("goalSummary", "goal_summary"),
        approval_mode=field("approvalMode", "approval_mode").lower(),
        participants_summary=_format_participants_summary(raw_participants),
    )


def build_event_card(event: Mapping[str, Any], *, base_url: str = "") -> dict[str, Any]:
    """Build a redacted Feishu interactive card for a subscribed Team Up event."""
    return _build_event_card(_normalize_event(event), base_url=base_url)


def _human_conclusion(event: _FeishuEvent) -> str:
    label = _EVENT_META.get(event.kind, ("通知", "blue"))[0]
    fallback = _HUMAN_CONCLUSION.get(event.kind, f"{label}，请查看任务详情")
    if event.kind == "task_accepted" and event.approval_mode == "turbo":
        fallback = "已自动验收合入完成，无需手动操作"
    raw = str(event.conclusion or "").strip()
    if not raw or _RAW_STATUS_TEXT_RE.match(raw):
        return fallback
    first_line = sanitize_feishu_text(raw, max_len=240, first_line_only=True)
    if not first_line or _RAW_STATUS_TEXT_RE.match(first_line):
        return fallback
    return first_line


def _build_event_card(event: _FeishuEvent, *, base_url: str) -> dict[str, Any]:
    label, template_color = _EVENT_META.get(event.kind, ("通知", "blue"))
    task_ref = sanitize_feishu_text(event.task_ref, max_len=80, first_line_only=True)
    project_name = sanitize_feishu_text(event.project_name, max_len=80, first_line_only=True)
    title = sanitize_feishu_text(event.title, max_len=120, first_line_only=True)
    goal_summary = sanitize_feishu_text(event.goal_summary, max_len=200, first_line_only=True)
    participants_summary = sanitize_feishu_text(event.participants_summary, max_len=240, first_line_only=True)
    if title == task_ref:
        title = ""
    conclusion_text = _human_conclusion(event)

    heading_label = label
    if project_name and title:
        heading = f"[{heading_label}] {project_name} · {title}"
    elif title:
        heading = f"[{heading_label}] {title}"
    elif project_name:
        heading = f"[{heading_label}] {project_name}"
    else:
        heading = f"[{heading_label}] {task_ref}".rstrip()
    if len(heading) > 120:
        heading = heading[:119].rstrip() + "…"

    did_parts: list[str] = []
    if title:
        did_parts.append(title)
    if goal_summary and goal_summary != title:
        did_parts.append(goal_summary)
    did_text = "；".join(did_parts) or conclusion_text

    body_lines = [
        f"**项目**：{project_name or '—'}",
        f"**做了什么**：{did_text}",
    ]
    if participants_summary:
        body_lines.append(f"**改动与检查**：{participants_summary}")
    body_lines.append(f"**结论**：{conclusion_text}")

    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": "\n".join(body_lines),
            },
        },
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": f"任务编号：{task_ref}" if task_ref else "任务编号：-",
                }
            ],
        },
    ]

    actions: list[dict[str, Any]] = []
    safe_task_ref = bool(task_ref and task_ref == event.task_ref)
    if (
        event.kind == "approval_required"
        and event.status == "pending_approval"
        and safe_task_ref
        and re.fullmatch(r"[A-Za-z0-9._-]{1,160}", event.request_id)
        and event.request_id == sanitize_feishu_text(event.request_id, max_len=160)
    ):
        for action, caption, style in (("approve", "批准", "primary"), ("reject", "拒绝", "danger")):
            actions.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": caption},
                "type": style,
                "value": {
                    "action": action,
                    "actionId": f"act-{secrets.token_hex(8)}",
                    "targetId": event.request_id,
                    "taskRef": task_ref,
                    "eventKind": event.kind,
                },
            })

    clean_base = _normalize_base_url(base_url)
    if clean_base and safe_task_ref:
        deep_link = f"{clean_base}/?task={quote(task_ref, safe='')}"
        actions.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "打开任务"},
                "type": "default",
                "url": deep_link,
            }
        )

    if actions:
        elements.append({"tag": "action", "actions": actions})

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": template_color,
            "title": {
                "tag": "plain_text",
                "content": heading,
            },
        },
        "elements": elements,
    }


class FeishuBotService:
    """Thread-safe Feishu bot service managing lifecycle, whitelist, dedup, rate limits, and routing."""

    def __init__(
        self,
        config: FeishuBotConfig,
        *,
        transport: FeishuTransport | None = None,
        callbacks: Mapping[str, Callable[..., Any]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        importer: Callable[[str], Any] = importlib.import_module,
    ) -> None:
        self._config = config
        self._transport: FeishuTransport = (
            transport
            if transport is not None
            else LarkOapiTransport(config.app_id, config.app_secret, importer=importer)
        )
        self._callbacks: dict[str, Callable[..., Any]] = dict(callbacks or {})
        self._clock = clock
        self._lock = threading.RLock()
        self._send_lock = threading.RLock()
        self._exec_lock = threading.RLock()
        self._state_gen = 0
        self._state = "disabled" if not config.enabled else "stopped"
        self._detail = ""
        self._event_dedup: OrderedDict[tuple[str, str, str], float] = OrderedDict()
        self._event_inflight: set[tuple[str, str, str]] = set()
        self._action_dedup: OrderedDict[str, float] = OrderedDict()
        self._rate_windows: OrderedDict[str, deque[float]] = OrderedDict()

    @property
    def config(self) -> FeishuBotConfig:
        return self._config

    @staticmethod
    def compute_reconnect_delay(attempt: int, *, base: float = 1.0, cap: float = 60.0) -> float:
        n = max(0, int(attempt))
        return min(float(cap), float(base) * (2 ** min(n, 10)))

    def redacted_status(self) -> dict[str, Any]:
        with self._lock:
            detail = self._detail
            ws_err = str(getattr(self._transport, "_last_error", "") or "")
            if ws_err and not detail:
                detail = ws_err
            elif ws_err and ws_err not in detail:
                detail = f"{detail}; {ws_err}"
            return self._config.redacted_status(state=self._state, detail=detail)

    def _handle_transport_failure(self, gen: int, reason: str) -> None:
        with self._lock:
            if self._state_gen != gen or self._state in ("stopped", "disabled", "failed"):
                return
            self._state = "failed"
            self._detail = str(reason or "transport_failed")

    def start(self) -> tuple[bool, str]:
        with self._exec_lock:
            with self._lock:
                if not self._config.enabled:
                    self._state = "disabled"
                    self._detail = "disabled_by_config"
                    return False, "disabled"
                if not self._config.has_credentials:
                    self._state = "disabled"
                    self._detail = "missing_credentials"
                    return False, "missing_credentials"
                if self._state == "running":
                    return True, "already_running"
                self._state_gen += 1
                gen = self._state_gen
                self._state = "starting"
                self._detail = ""

            start_kwargs: dict[str, Any] = {
                "on_message": lambda evt, _gen=gen: self.handle_inbound_message(evt, _expected_gen=_gen),
                "on_card_action": lambda evt, _gen=gen: self.handle_card_action(evt, _expected_gen=_gen),
            }
            on_failure = lambda reason, _gen=gen: self._handle_transport_failure(_gen, reason)  # noqa: E731
            if _accepts_kwarg(self._transport.start, "on_failure"):
                start_kwargs["on_failure"] = on_failure
            if _accepts_kwarg(self._transport.start, "on_exit"):
                start_kwargs["on_exit"] = on_failure
            try:
                ok, reason = self._transport.start(**start_kwargs)
            except Exception as exc:
                with self._lock:
                    if self._state_gen == gen and self._state not in ("failed", "stopped"):
                        self._state = "failed"
                        self._detail = f"transport_start_exception:{type(exc).__name__}"
                    return False, self._detail

            with self._lock:
                if self._state_gen != gen or self._state in ("failed", "stopped"):
                    return False, self._detail or "transport_failed"
                if ok:
                    self._state = "running"
                    self._detail = reason or "started"
                    return True, self._detail
                if reason == "dependency_missing":
                    self._state = "dependency_missing"
                elif reason == "missing_credentials":
                    self._state = "disabled"
                else:
                    self._state = "error"
                self._detail = reason or "start_failed"
                return False, self._detail

    def stop(self) -> None:
        with self._exec_lock:
            with self._lock:
                self._state_gen += 1
                if self._state != "disabled":
                    self._state = "stopped"
                self._detail = "stopped"
        try:
            self._transport.stop()
        except Exception:
            pass

    def is_authorized(self, *, open_id: str = "", chat_id: str = "") -> bool:
        """Strict fail-closed whitelist check. Empty whitelist denies ALL inbound traffic."""
        oid = str(open_id or "").strip()
        cid = str(chat_id or "").strip()
        allowed_o = self._config.allowed_open_ids
        allowed_c = self._config.allowed_chat_ids
        if not allowed_o and not allowed_c:
            return False
        if allowed_o and oid not in allowed_o:
            return False
        if allowed_c and cid not in allowed_c:
            return False
        return True

    def _remember_event_key(self, key: tuple[str, str, str]) -> bool:
        """Return True if key is new, False if duplicate."""
        with self._lock:
            if key in self._event_dedup:
                return False
            self._event_dedup[key] = self._clock()
            while len(self._event_dedup) > _MAX_DEDUP_ENTRIES:
                self._event_dedup.popitem(last=False)
            return True

    def _is_action_duplicate(self, dedup_id: str, *, ttl_sec: float | None = None) -> bool:
        """Read-only check whether dedup_id is currently recorded (honoring optional TTL)."""
        clean = str(dedup_id or "").strip()
        if not clean:
            return False
        now = self._clock()
        with self._lock:
            ts = self._action_dedup.get(clean)
            if ts is None:
                return False
            if ttl_sec is not None and (now - ts) >= ttl_sec:
                self._action_dedup.pop(clean, None)
                return False
            return True

    def _remember_action_id(self, dedup_id: str, *, ttl_sec: float | None = None) -> bool:
        """Return True if dedup_id is new (or expired beyond ttl_sec), False if duplicate."""
        clean = str(dedup_id or "").strip()
        if not clean:
            return True
        now = self._clock()
        with self._lock:
            ts = self._action_dedup.get(clean)
            if ts is not None and (ttl_sec is None or (now - ts) < ttl_sec):
                return False
            self._action_dedup.pop(clean, None)
            self._action_dedup[clean] = now
            while len(self._action_dedup) > _MAX_DEDUP_ENTRIES:
                self._action_dedup.popitem(last=False)
            return True

    def _allow_rate_limit(self, actor_key: str) -> bool:
        now = self._clock()
        limit = self._config.rate_limit_per_min
        cutoff = now - 60.0
        with self._lock:
            stale_keys = [
                k for k, dq in self._rate_windows.items()
                if not dq or dq[-1] <= cutoff
            ]
            for k in stale_keys:
                self._rate_windows.pop(k, None)
            if len(self._rate_windows) >= _MAX_DEDUP_ENTRIES and actor_key not in self._rate_windows:
                self._rate_windows.popitem(last=False)
            q = self._rate_windows.get(actor_key)
            if q is None:
                q = deque()
                self._rate_windows[actor_key] = q
            else:
                self._rate_windows.move_to_end(actor_key)
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True

    def _outbound_targets(self) -> list[tuple[str, str]]:
        if self._config.allowed_chat_ids:
            return [("chat_id", cid) for cid in self._config.allowed_chat_ids]
        if self._config.allowed_open_ids:
            return [("open_id", oid) for oid in self._config.allowed_open_ids]
        return []

    def handle_teamup_event(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Push a redacted interactive card for subscribed Team Up lifecycle events."""
        inactive = {"ok": False, "sent": False, "reason": "disabled_or_not_running"}
        with self._lock:
            if not self._config.enabled or self._state != "running":
                return inactive
        if not isinstance(event, Mapping):
            return {"ok": False, "sent": False, "reason": "invalid_event"}
        normalized = _normalize_event(event)
        if normalized.kind not in SUBSCRIBED_EVENTS:
            return {"ok": True, "sent": False, "reason": "unsubscribed_event"}
        if not normalized.task_ref or _CONTROL_CHARS_RE.search(normalized.task_ref):
            return {"ok": False, "sent": False, "reason": "missing_task_ref"}
        targets = self._outbound_targets()
        if not targets:
            return {"ok": False, "sent": False, "reason": "whitelist_empty"}

        if normalized.kind == "ready_to_accept":
            meta = event.get("meta") if isinstance(event.get("meta"), Mapping) else {}
            approval_mode = str(
                event.get("approvalMode") or event.get("approval_mode")
                or meta.get("approvalMode") or meta.get("approval_mode") or ""
            ).strip().lower()
            auto_accept_err = event.get("autoAcceptError") or meta.get("autoAcceptError")
            review_blocked = bool(
                event.get("reviewBlocked") or meta.get("reviewBlocked")
                or str(meta.get("status") or "").strip().lower() == "review_blocked"
            )
            turbo_eligible = event.get("turboAutoAcceptEligible", meta.get("turboAutoAcceptEligible", True))
            if (
                approval_mode == "turbo"
                and not auto_accept_err
                and not review_blocked
                and turbo_eligible is not False
            ):
                return {"ok": True, "sent": False, "reason": "turbo_auto_accept_pending"}

        dedup_key = (normalized.kind, normalized.task_ref, normalized.round_key)
        with self._lock:
            if dedup_key in self._event_dedup or dedup_key in self._event_inflight:
                return {
                    "ok": True,
                    "sent": False,
                    "deduplicated": True,
                    "dedupKey": list(dedup_key),
                }
            self._event_inflight.add(dedup_key)

        deliveries: list[dict[str, Any]] = []
        any_sent = False
        try:
            card = _build_event_card(normalized, base_url=self._config.base_url)
            for recv_type, target_id in targets:
                with self._send_lock:
                    with self._lock:
                        running = self._config.enabled and self._state == "running"
                    if not running:
                        if not deliveries:
                            return inactive
                        break
                    try:
                        ok, reason = self._transport.send_card(target_id, card, receive_id_type=recv_type)
                    except Exception as exc:
                        ok, reason = False, f"send_exception:{type(exc).__name__}"
                deliveries.append({"receiveIdType": recv_type, "targetId": target_id, "ok": ok, "reason": reason})
                if ok:
                    any_sent = True
            if any_sent:
                self._remember_event_key(dedup_key)
        finally:
            with self._lock:
                self._event_inflight.discard(dedup_key)
        return {
            "ok": any_sent,
            "sent": any_sent,
            "deduplicated": False,
            "dedupKey": list(dedup_key),
            "card": card,
            "deliveries": deliveries,
        }

    def _invoke_callback(self, name: str, *args: Any, **kwargs: Any) -> tuple[bool, str]:
        cb = self._callbacks.get(name)
        if not callable(cb):
            return False, f"未注册指令处理器: {name}"
        try:
            res = cb(*args, **kwargs)
            if isinstance(res, Mapping):
                msg = res.get("message") or res.get("summary") or json.dumps(dict(res), ensure_ascii=False)
                return bool(res.get("ok", True)), sanitize_feishu_text(msg, max_len=600)
            return True, sanitize_feishu_text(res, max_len=600)
        except Exception as exc:
            return False, sanitize_feishu_text(f"执行失败 ({type(exc).__name__}): {exc}", max_len=300)

    def _reply_text(self, *, chat_id: str, open_id: str, text: str) -> None:
        with self._send_lock:
            with self._lock:
                if not self._config.enabled or self._state != "running":
                    return
            safe = sanitize_feishu_text(text, max_len=600)
            if not safe:
                return
            try:
                if chat_id:
                    self._transport.send_text(chat_id, safe, receive_id_type="chat_id")
                elif open_id:
                    self._transport.send_text(open_id, safe, receive_id_type="open_id")
            except Exception:
                pass

    def handle_inbound_message(
        self, payload: Mapping[str, Any], *, _expected_gen: int | None = None
    ) -> dict[str, Any]:
        """Handle an inbound Feishu text message with whitelist, dedup, rate limit, and command routing."""
        with self._lock:
            if _expected_gen is not None and _expected_gen != self._state_gen:
                return {"ok": False, "accepted": False, "reason": "stale_connection_generation"}
            if not self._config.enabled or self._state != "running":
                return {"ok": False, "accepted": False, "reason": "disabled_or_not_running"}
            gen = self._state_gen if _expected_gen is None else _expected_gen
        if not isinstance(payload, Mapping):
            return {"ok": False, "accepted": False, "reason": "invalid_payload"}
        open_id = str(payload.get("open_id") or payload.get("openId") or "").strip()
        chat_id = str(payload.get("chat_id") or payload.get("chatId") or "").strip()
        if not self.is_authorized(open_id=open_id, chat_id=chat_id):
            return {"ok": False, "accepted": False, "reason": "unauthorized"}

        message_id = str(payload.get("message_id") or payload.get("messageId") or "").strip()
        event_id = str(payload.get("event_id") or payload.get("eventId") or message_id or "").strip()
        msg_identity = message_id or event_id
        actor_key = open_id or chat_id
        raw_text = str(payload.get("text") or "")
        is_fallback = not event_id
        dedup_key = (
            f"msg-fb:{hashlib.sha256(f'msg:{actor_key}:{raw_text}'.encode('utf-8')).hexdigest()[:24]}"
            if is_fallback
            else f"msg:{event_id}"
        )
        dedup_ttl = _FALLBACK_DEDUP_TTL_SEC if is_fallback else None
        if self._is_action_duplicate(dedup_key, ttl_sec=dedup_ttl):
            return {"ok": True, "accepted": False, "deduplicated": True, "reason": "duplicate_event"}

        if not self._allow_rate_limit(actor_key):
            return {"ok": False, "accepted": False, "reason": "rate_limited"}

        parsed = parse_command(raw_text)
        if parsed is None:
            return {"ok": True, "accepted": False, "reason": "not_a_command"}
        cmd = str(parsed.get("command") or "")
        if "error" in parsed:
            reply = f"参数错误：{parsed['error']}"
            self._reply_text(chat_id=chat_id, open_id=open_id, text=reply)
            return {"ok": False, "accepted": True, "command": cmd, "reply": reply}
        if cmd == "unknown":
            reply = "不支持的指令，可用：/status、/tasks、/approve <id>、/reject <id>、/dispatch <project> <prompt>"
            self._reply_text(chat_id=chat_id, open_id=open_id, text=reply)
            return {"ok": False, "accepted": True, "command": "unknown", "reply": reply}

        if cmd == "dispatch":
            prompt_err = _validate_dispatch_prompt(parsed["prompt"])
            if prompt_err:
                reply = f"需求已拒收：{prompt_err}"
                self._reply_text(chat_id=chat_id, open_id=open_id, text=reply)
                return {"ok": False, "accepted": False, "reason": prompt_err, "reply": reply}

        if not self._remember_action_id(dedup_key, ttl_sec=dedup_ttl):
            return {"ok": True, "accepted": False, "deduplicated": True, "reason": "duplicate_event"}

        with self._exec_lock:
            with self._lock:
                active = self._config.enabled and self._state == "running" and self._state_gen == gen
            if not active:
                with self._lock:
                    self._action_dedup.pop(dedup_key, None)
                return {"ok": False, "accepted": False, "reason": "disabled_or_not_running"}
            if cmd == "status":
                ok, reply = self._invoke_callback("status")
            elif cmd == "tasks":
                ok, reply = self._invoke_callback("tasks")
            elif cmd == "approve":
                ok, reply = self._invoke_callback("approve", parsed["target_id"], actor=open_id)
            elif cmd == "reject":
                ok, reply = self._invoke_callback("reject", parsed["target_id"], actor=open_id)
            elif cmd == "dispatch":
                req_kwargs: dict[str, Any] = {"actor": open_id}
                cb = self._callbacks.get("dispatch")
                if msg_identity and callable(cb) and _accepts_kwarg(cb, "request_id"):
                    req_id = f"feishu-{hashlib.sha256(f'{self._config.app_id}:{msg_identity}'.encode('utf-8')).hexdigest()[:24]}"
                    req_kwargs["request_id"] = req_id
                ok, reply = self._invoke_callback(
                    "dispatch",
                    parsed["project"],
                    parsed["prompt"],
                    **req_kwargs,
                )
            else:
                ok, reply = False, "不支持的指令"

        self._reply_text(chat_id=chat_id, open_id=open_id, text=reply)
        return {"ok": ok, "accepted": True, "command": cmd, "reply": reply}

    def handle_card_action(
        self, payload: Mapping[str, Any], *, _expected_gen: int | None = None
    ) -> dict[str, Any]:
        """Handle an interactive Feishu card button callback (approve/reject) with idempotency."""
        with self._lock:
            if _expected_gen is not None and _expected_gen != self._state_gen:
                return {"ok": False, "accepted": False, "reason": "stale_connection_generation"}
            if not self._config.enabled or self._state != "running":
                return {"ok": False, "accepted": False, "reason": "disabled_or_not_running"}
            gen = self._state_gen if _expected_gen is None else _expected_gen
        if not isinstance(payload, Mapping):
            return {"ok": False, "accepted": False, "reason": "invalid_payload"}
        open_id = str(payload.get("open_id") or payload.get("openId") or "").strip()
        chat_id = str(payload.get("chat_id") or payload.get("chatId") or "").strip()
        if not self.is_authorized(open_id=open_id, chat_id=chat_id):
            return {"ok": False, "accepted": False, "reason": "unauthorized"}

        action = str(payload.get("action") or "").strip().lower()
        target_id = str(payload.get("target_id") or payload.get("targetId") or "").strip()
        if action not in ("approve", "reject") or not target_id:
            return {"ok": False, "accepted": False, "reason": "invalid_card_action"}

        actor_key = open_id or chat_id
        action_id = str(
            payload.get("action_id")
            or payload.get("actionId")
            or payload.get("event_id")
            or payload.get("eventId")
            or ""
        ).strip()
        is_fallback = not action_id
        dedup_key = (
            f"card-fb:{hashlib.sha256(f'card:{actor_key}:{action}:{target_id}'.encode('utf-8')).hexdigest()[:24]}"
            if is_fallback
            else f"card:{action_id}"
        )
        dedup_ttl = _FALLBACK_DEDUP_TTL_SEC if is_fallback else None
        if self._is_action_duplicate(dedup_key, ttl_sec=dedup_ttl):
            return {"ok": True, "accepted": False, "deduplicated": True, "reason": "duplicate_action"}

        if not self._allow_rate_limit(actor_key):
            return {"ok": False, "accepted": False, "reason": "rate_limited"}

        if not self._remember_action_id(dedup_key, ttl_sec=dedup_ttl):
            return {"ok": True, "accepted": False, "deduplicated": True, "reason": "duplicate_action"}

        task_ref = str(payload.get("task_ref") or payload.get("taskRef") or "").strip()
        identity = {"task_ref": task_ref} if task_ref else {}
        with self._exec_lock:
            with self._lock:
                active = self._config.enabled and self._state == "running" and self._state_gen == gen
            if not active:
                with self._lock:
                    self._action_dedup.pop(dedup_key, None)
                return {"ok": False, "accepted": False, "reason": "disabled_or_not_running"}
            ok, reply = self._invoke_callback(action, target_id, actor=open_id, **identity)
        return {
            "ok": ok,
            "accepted": True,
            "action": action,
            "targetId": target_id,
            "reply": reply,
            "toast": {
                "type": "success" if ok else "error",
                "content": reply or ("操作成功" if ok else "操作失败"),
            },
        }


def build_feishu_callbacks(
    store: TeamUpStore,
    scheduler: DispatchScheduler | None = None,
    runtime: RuntimeAdapter | None = None,
) -> dict[str, Callable[..., Any]]:
    """Bind authorized Feishu commands to the workbench store and scheduler."""
    from .store import StoreError

    decision_lock = threading.Lock()

    def status() -> str:
        phases = Counter(run["phase"] for run in store.list_runs())
        service = "运行中"
        if scheduler is not None and scheduler.is_draining():
            service = "排空中"
        elif scheduler is not None and scheduler.is_admission_paused():
            service = "调度暂停"
        return (
            f"Team Up {service}\n运行中 {phases['open']} · 待批准 {phases['pending_approval']}"
            f" · 待验收 {phases['collect_ready']}"
        )

    def tasks() -> str:
        labels = {"open": "运行中", "pending_approval": "待批准", "collect_ready": "待验收",
                  "accepted": "已验收", "failed": "失败", "cancelled": "已取消"}
        rows = store.list_runs()[:5]
        return "\n".join(
            f"{run['taskRef']} · {labels.get(run['phase'], run['phase'])} · "
            f"{sanitize_feishu_text(run['title'], max_len=80, first_line_only=True)}"
            for run in rows
        ) or "暂无任务"

    def dispatch(project_id: str, prompt: str, *, actor: str = "", request_id: str = "") -> dict[str, Any]:
        del actor
        prompt_text = str(prompt or "").strip()
        prompt_err = _validate_dispatch_prompt(prompt_text)
        if prompt_err:
            return {"ok": False, "message": f"需求已拒收：{prompt_err}"}
        req_id = str(request_id or "").strip()
        if req_id:
            existing = store.get_run_by_request_id(req_id)
            if existing is not None:
                detail = existing.get("detail") or {}
                existing_ref = str(existing.get("taskRef") or detail.get("taskRef") or "")
                return {
                    "ok": True,
                    "message": f"该消息已处理，任务 {existing_ref} 已存在，不重复建单",
                    "deduplicated": True,
                    "taskRef": existing_ref,
                }
        project = store.get_project(project_id)
        if not project or project["archived"]:
            return {"ok": False, "message": f"项目不存在或已归档：{project_id}"}
        title = prompt_text.splitlines()[0][:120] if prompt_text else ""
        if not title:
            return {"ok": False, "message": "任务说明不能为空"}
        detail = store.create_run(
            project_id=project_id, title=title, scope=prompt_text,
            cards=[{"cardId": "card-1", "title": title, "summary": prompt_text, "paths": ["*"]}],
            request_id=req_id,
        )
        if scheduler is not None:
            scheduler.wake()
        return {"ok": True, "message": f"已创建任务 {detail['taskRef']}"}

    def decide(ref: str, *, approve: bool, task_ref: str) -> dict[str, Any]:
        # A button and a slash command may arrive concurrently for the same request.
        with decision_lock:
            detail = store.get_run_detail(task_ref or ref)
            if detail is None:
                return {"ok": False, "message": f"未找到任务或审批请求：{ref}"}
            if task_ref and (detail["taskRef"] != task_ref or detail["startRequestId"] != ref):
                return {"ok": False, "message": "审批请求与当前任务不匹配"}
            task_ref = detail["taskRef"]
            if detail["archived"] or detail["status"] != "pending_approval":
                return {"ok": False, "message": f"任务 {task_ref} 已处理或当前不可审批"}
            try:
                if approve:
                    updated = store.approve_run(ref, expected_status="pending_approval")
                    if updated["startState"] != "committed":
                        return {"ok": False, "message": f"任务 {task_ref} 当前不可批准"}
                    if scheduler is not None:
                        scheduler.wake()
                    return {"ok": True, "message": f"已批准任务 {task_ref} 开工"}
                store.cancel_run(
                    ref, runtime=runtime, reason="feishu_rejected",
                    expected_status="pending_approval",
                )
            except StoreError as exc:
                return {"ok": False, "message": f"任务 {task_ref} 状态已变更，操作未执行：{exc.message}"}
            return {"ok": True, "message": f"已拒绝任务 {task_ref}"}

    return {
        "status": status,
        "tasks": tasks,
        "dispatch": dispatch,
        "approve": lambda ref, actor="", task_ref="": decide(ref, approve=True, task_ref=task_ref),
        "reject": lambda ref, actor="", task_ref="": decide(ref, approve=False, task_ref=task_ref),
    }


def create_feishu_bot_service(
    data_root: Path | str,
    store: TeamUpStore | None = None,
    scheduler: DispatchScheduler | None = None,
    runtime: RuntimeAdapter | None = None,
    config: FeishuBotConfig | None = None,
    transport: FeishuTransport | None = None,
) -> FeishuBotService:
    """Assemble the Feishu service used by the daemon."""
    return FeishuBotService(
        config=config if config is not None else FeishuBotConfig.load(data_root),
        transport=transport,
        callbacks=build_feishu_callbacks(store, scheduler, runtime) if store is not None else None,
    )
