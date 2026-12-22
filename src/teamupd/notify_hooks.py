"""Terminal task notification hooks (Webhook / Feishu / peer_bridge) for Team Up."""
from __future__ import annotations

from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit
import urllib.request

from trisession.readable_diff import redact_secrets_only


TERMINAL_NOTIFY_STATUSES = frozenset((
    "ready_to_accept",
    "accepted",
    "review_blocked",
    "failed",
    "cancelled",
))
DEFAULT_NOTIFY_STATUSES = (
    "ready_to_accept",
    "accepted",
    "review_blocked",
    "failed",
)

_BRIDGE_ALIAS_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_ALLOWED_NOTIFY_KEYS = frozenset((
    "webhookUrl",
    "webhook_url",
    "bridgeAlias",
    "bridge_alias",
    "events",
))
_LOOPBACK_HOSTS = frozenset(("127.0.0.1", "localhost", "::1"))
_TERMINAL_TRIGGER_KINDS = frozenset((
    "review_blocked",
    "workbench_sync",
    "approval_decided",
    "run_completed",
    "run_failed",
    "run_cancelled",
    "task_terminal",
    "final_approval",
))


def _validate_webhook_url(raw_url: Any) -> str:
    if not isinstance(raw_url, str):
        raise ValueError("invalid_notify_webhook_url")
    url = raw_url.strip()
    if not url or len(url) > 512:
        raise ValueError("invalid_notify_webhook_url")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("invalid_notify_webhook_url")
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise ValueError("invalid_notify_webhook_scheme")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("invalid_notify_webhook_userinfo")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("invalid_notify_webhook_port") from exc
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("invalid_notify_webhook_host")
    if host in ("0.0.0.0", "::", "169.254.169.254"):
        raise ValueError("invalid_notify_webhook_ssrf")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if ip_obj.is_unspecified or ip_obj.is_link_local or ip_obj.is_multicast:
            raise ValueError("invalid_notify_webhook_ssrf")
    if scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise ValueError("invalid_notify_webhook_http_non_loopback")
    return url


def validate_notify_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize optional per-run or default terminal notify config."""
    if raw is None or raw == {}:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("invalid_notify_config")
    unknown = set(raw.keys()) - _ALLOWED_NOTIFY_KEYS
    if unknown:
        raise ValueError("invalid_notify_config_key")

    has_camel_url = "webhookUrl" in raw and raw["webhookUrl"] is not None
    has_snake_url = "webhook_url" in raw and raw["webhook_url"] is not None
    if has_camel_url and has_snake_url and raw["webhookUrl"] != raw["webhook_url"]:
        raise ValueError("conflicting_notify_webhook_url")
    raw_url = raw["webhookUrl"] if has_camel_url else raw.get("webhook_url")

    has_camel_alias = "bridgeAlias" in raw and raw["bridgeAlias"] is not None
    has_snake_alias = "bridge_alias" in raw and raw["bridge_alias"] is not None
    if has_camel_alias and has_snake_alias and raw["bridgeAlias"] != raw["bridge_alias"]:
        raise ValueError("conflicting_notify_bridge_alias")
    raw_alias = raw["bridgeAlias"] if has_camel_alias else raw.get("bridge_alias")

    out: dict[str, Any] = {}
    if raw_url is not None and raw_url != "":
        out["webhookUrl"] = _validate_webhook_url(raw_url)
    elif raw_url == "":
        raise ValueError("invalid_notify_webhook_url")

    if raw_alias is not None and raw_alias != "":
        if not isinstance(raw_alias, str) or not _BRIDGE_ALIAS_RE.fullmatch(raw_alias):
            raise ValueError("invalid_notify_bridge_alias")
        out["bridgeAlias"] = raw_alias
    elif raw_alias == "":
        raise ValueError("invalid_notify_bridge_alias")

    parsed_events: list[str] | None = None
    if "events" in raw and raw["events"] is not None:
        raw_events = raw["events"]
        if not isinstance(raw_events, (list, tuple)) or len(raw_events) == 0:
            raise ValueError("invalid_notify_events")
        parsed_events = []
        for item in raw_events:
            if not isinstance(item, str):
                raise ValueError("invalid_notify_events")
            st = item.strip().lower()
            if st not in TERMINAL_NOTIFY_STATUSES:
                raise ValueError("invalid_notify_events")
            if st not in parsed_events:
                parsed_events.append(st)

    if not out:
        return {}
    out["events"] = parsed_events if parsed_events is not None else list(DEFAULT_NOTIFY_STATUSES)
    return out


def _is_feishu_webhook(url: str) -> bool:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").strip().lower()
    path = parsed.path or ""
    is_feishu_host = (
        host == "feishu.cn"
        or host.endswith(".feishu.cn")
        or host == "larksuite.com"
        or host.endswith(".larksuite.com")
    )
    return is_feishu_host and "/open-apis/bot/v2/hook/" in path


def _format_webhook_body(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    if _is_feishu_webhook(url):
        task_ref = str(payload.get("taskRef") or "")
        status = str(payload.get("status") or "")
        title = str(payload.get("title") or "")
        summary = str(payload.get("summary") or "")
        header = f"[TeamUp] {task_ref} ({status})"
        if title:
            header = f"{header} {title}"
        text = f"{header}\n{summary}".strip() if summary else header
        return {
            "msg_type": "text",
            "content": {"text": redact_secrets_only(text)},
        }
    return dict(payload)


def _default_http_post(url: str, body: dict[str, Any]) -> None:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        resp.read(256)


def _default_bridge_sender(alias: str, payload: dict[str, Any]) -> None:
    raw_script = str(os.environ.get("TEAMUP_PEER_BRIDGE_SCRIPT") or "").strip()
    if not raw_script:
        return
    script_path = Path(raw_script).expanduser()
    if script_path.suffix.lower() != ".py" or not script_path.is_file():
        return
    msg = json.dumps(payload, ensure_ascii=False)
    subprocess.run(
        [sys.executable, "-B", str(script_path), "send-to-ag", "--to", alias, "--message", msg],
        shell=False,
        timeout=10.0,
        capture_output=True,
        text=True,
        check=False,
    )


class TerminalNotifyService:
    """Asynchronous, idempotent terminal task notification dispatcher."""

    def __init__(
        self,
        store: Any,
        *,
        http_post: Callable[[str, dict[str, Any]], Any] | None = None,
        bridge_sender: Callable[[str, dict[str, Any]], Any] | None = None,
        enabled: bool = True,
    ) -> None:
        self.store = store
        self._http_post = http_post or _default_http_post
        self._bridge_sender = bridge_sender or _default_bridge_sender
        self.enabled = bool(enabled)
        self._queue: queue.Queue[tuple[dict[str, Any], dict[str, Any]] | None] = queue.Queue(maxsize=64)
        self._cond = threading.Condition()
        self._pending = 0
        self._stopped = False
        self._worker = threading.Thread(
            target=self._run_loop,
            name="teamupd-terminal-notify",
            daemon=True,
        )
        self._worker.start()

    def _resolve_status_and_detail(
        self,
        ev: dict[str, Any],
        task_ref: str,
    ) -> tuple[str | None, dict[str, Any] | None]:
        kind = str(ev.get("kind") or "").strip().lower()
        if kind not in _TERMINAL_TRIGGER_KINDS:
            return None, None
        meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
        detail: dict[str, Any] | None = None
        get_detail = getattr(self.store, "get_run_detail", None)
        if callable(get_detail):
            try:
                raw_detail = get_detail(task_ref)
                if isinstance(raw_detail, dict):
                    detail = raw_detail
            except Exception:
                detail = None
        if kind == "review_blocked":
            return "review_blocked", detail
        for cand in (
            (detail or {}).get("status"),
            meta.get("status"),
            meta.get("runStatus"),
            meta.get("terminalState"),
        ):
            st = str(cand or "").strip().lower()
            if st in TERMINAL_NOTIFY_STATUSES:
                return st, detail
        if isinstance(detail, dict) and detail.get("collectReady") is True:
            return "ready_to_accept", detail
        return None, detail

    def _resolve_notify_config(self, task_ref: str) -> dict[str, Any]:
        default_cfg: dict[str, Any] = {}
        get_setting = getattr(self.store, "get_setting", None)
        if callable(get_setting):
            try:
                raw_default = get_setting("terminal_notify_default", {})
                if isinstance(raw_default, dict) and raw_default:
                    default_cfg = validate_notify_config(raw_default)
            except Exception:
                default_cfg = {}

        run_cfg: dict[str, Any] = {}
        get_run_cfg = getattr(self.store, "get_run_notify_config", None)
        if callable(get_run_cfg):
            try:
                raw_run = get_run_cfg(task_ref)
                if isinstance(raw_run, dict) and raw_run:
                    run_cfg = validate_notify_config(raw_run)
            except Exception:
                run_cfg = {}

        merged: dict[str, Any] = {}
        if default_cfg.get("webhookUrl"):
            merged["webhookUrl"] = default_cfg["webhookUrl"]
        if default_cfg.get("bridgeAlias"):
            merged["bridgeAlias"] = default_cfg["bridgeAlias"]
        if default_cfg.get("events"):
            merged["events"] = list(default_cfg["events"])
        if run_cfg.get("webhookUrl"):
            merged["webhookUrl"] = run_cfg["webhookUrl"]
        if run_cfg.get("bridgeAlias"):
            merged["bridgeAlias"] = run_cfg["bridgeAlias"]
        if run_cfg.get("events"):
            merged["events"] = list(run_cfg["events"])
        if not merged.get("webhookUrl") and not merged.get("bridgeAlias"):
            return {}
        if not merged.get("events"):
            merged["events"] = list(DEFAULT_NOTIFY_STATUSES)
        return merged

    def handle_event(self, ev: dict[str, Any]) -> None:
        if not self.enabled or not isinstance(ev, dict):
            return
        task_ref = str(ev.get("taskId") or ev.get("taskRef") or "").strip()
        if not task_ref or task_ref == "TASK-00000000":
            return
        status, detail = self._resolve_status_and_detail(ev, task_ref)
        if not status or status not in TERMINAL_NOTIFY_STATUSES:
            return
        cfg = self._resolve_notify_config(task_ref)
        if not cfg or status not in (cfg.get("events") or ()):
            return
        claim_fn = getattr(self.store, "claim_terminal_notify_slot", None)
        if callable(claim_fn):
            try:
                if not claim_fn(task_ref, status):
                    return
            except Exception:
                return

        project_id = str((detail or {}).get("projectId") or ev.get("projectId") or "")
        title = redact_secrets_only(str((detail or {}).get("title") or ""))[:160]
        raw_summary = str(ev.get("text") or (detail or {}).get("phase") or status)
        summary = redact_secrets_only(raw_summary)[:500]
        ts = str(ev.get("ts") or datetime.now(timezone.utc).isoformat())
        payload = {
            "event": "teamup.task.terminal",
            "taskRef": task_ref,
            "projectId": project_id,
            "status": status,
            "title": title,
            "summary": summary,
            "ts": ts,
        }
        with self._cond:
            if self._stopped:
                return
            try:
                self._queue.put_nowait((cfg, payload))
            except queue.Full:
                return
            self._pending += 1

    def _deliver(self, cfg: dict[str, Any], payload: dict[str, Any]) -> None:
        url = cfg.get("webhookUrl")
        if isinstance(url, str) and url:
            try:
                body = _format_webhook_body(url, payload)
                self._http_post(url, body)
            except Exception:
                pass
        alias = cfg.get("bridgeAlias")
        if isinstance(alias, str) and alias:
            try:
                self._bridge_sender(alias, dict(payload))
            except Exception:
                pass

    def _run_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            cfg, payload = item
            try:
                self._deliver(cfg, payload)
            except Exception:
                pass
            finally:
                with self._cond:
                    self._pending = max(0, self._pending - 1)
                    if self._pending == 0:
                        self._cond.notify_all()

    def flush(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while self._pending > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def stop(self, timeout: float = 2.0) -> None:
        with self._cond:
            if self._stopped:
                return
            self._stopped = True
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._worker.is_alive():
            self._worker.join(timeout=max(0.0, float(timeout)))
