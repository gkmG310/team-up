"""Terminal task notification hooks (Webhook / Feishu / peer_bridge) for Team Up."""
from __future__ import annotations

from datetime import datetime, timezone
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import queue
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Mapping
import urllib.error
from urllib.parse import urlsplit
import urllib.request
import uuid

from trisession.readable_diff import redact_secrets_only

from .env_sync import windows_no_window_kwargs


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
_RETRYABLE_NOTIFY_STATUSES = frozenset((
    "ready_to_accept",
    "review_blocked",
    "failed",
))

_BRIDGE_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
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
    "artifact_accepted",
    "run_completed",
    "run_failed",
    "run_cancelled",
    "task_terminal",
    "final_approval",
))
_ADMIN_WORKBENCH_ACTIONS = frozenset((
    "rename",
    "archive",
    "unarchive",
    "delete",
    "move",
))
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
_NUMERIC_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")
_HANDOFF_MAX_CHARS = 4000


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler that blocks 301/302/303/307/308 redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"redirect_blocked:{code}",
            headers,
            fp,
        )


def _is_global_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj in _NAT64_NET:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return False
    return bool(ip_obj.is_global) and not (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _is_alternate_ip_literal(host: str) -> bool:
    if not host:
        return False
    if _NUMERIC_LABEL_RE.fullmatch(host):
        return True
    parts = host.split(".")
    if len(parts) >= 2 and all(_NUMERIC_LABEL_RE.fullmatch(p) for p in parts):
        # Reject octal/hex/shortened dotted IP forms (e.g. 0177.0.0.1, 0x7f.0.0.1, 127.1)
        if len(parts) != 4:
            return True
        for p in parts:
            if p.lower().startswith("0x") or (len(p) > 1 and p.startswith("0")):
                return True
    return False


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
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid_notify_webhook_port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("invalid_notify_webhook_port")
    raw_host = (parsed.hostname or "").strip().lower()
    host = raw_host.rstrip(".")
    if not host:
        raise ValueError("invalid_notify_webhook_host")
    if _is_alternate_ip_literal(host):
        raise ValueError("invalid_notify_webhook_ssrf")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if scheme == "http":
        if host not in _LOOPBACK_HOSTS:
            raise ValueError("invalid_notify_webhook_http_non_loopback")
        return url

    # https://
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("invalid_notify_webhook_ssrf")
    if ip_obj is not None and not _is_global_public_ip(ip_obj):
        raise ValueError("invalid_notify_webhook_ssrf")
    return url


def _assert_safe_resolved_host(url: str) -> list[str]:
    """Resolve destination hostname at send time and return validated IPs."""
    clean_url = _validate_webhook_url(url)
    parsed = urlsplit(clean_url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port or (443 if scheme == "https" else 80)
    if scheme == "http" and host in _LOOPBACK_HOSTS:
        try:
            ip_obj = ipaddress.ip_address(host)
            return [str(ip_obj)]
        except ValueError:
            pass
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            return ["127.0.0.1"]
        loopbacks: list[str] = []
        for info in infos:
            addr_str = str(info[4][0]).split("%", 1)[0]
            try:
                ip_obj = ipaddress.ip_address(addr_str)
            except ValueError:
                continue
            if ip_obj.is_loopback and addr_str not in loopbacks:
                loopbacks.append(addr_str)
        return loopbacks or ["127.0.0.1"]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("invalid_notify_webhook_dns") from exc
    if not infos:
        raise ValueError("invalid_notify_webhook_dns")
    resolved_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        addr_str = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(addr_str)
        except ValueError as exc:
            raise ValueError("invalid_notify_webhook_ssrf") from exc
        if not _is_global_public_ip(ip_obj):
            raise ValueError("invalid_notify_webhook_ssrf")
        if addr_str not in resolved_ips:
            resolved_ips.append(addr_str)
    if not resolved_ips:
        raise ValueError("invalid_notify_webhook_dns")
    return resolved_ips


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
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    path = parsed.path or ""
    is_feishu_host = (
        host == "feishu.cn"
        or host.endswith(".feishu.cn")
        or host == "larksuite.com"
        or host.endswith(".larksuite.com")
    )
    return is_feishu_host and path.startswith("/open-apis/bot/v2/hook/")


_CARD_STATUS_LABELS: dict[str, str] = {
    "ready_to_accept": "待验收",
    "accepted": "已完成",
    "review_blocked": "审查阻断",
    "failed": "执行失败",
    "cancelled": "已取消",
}
_CARD_STATUS_CONCLUSIONS: dict[str, str] = {
    "ready_to_accept": "执行与检查已完成，等待确认验收",
    "accepted": "任务已验收合入完成",
    "review_blocked": "复核发现阻断项，已暂停自动合入",
    "failed": "任务执行失败，请查看异常原因",
    "cancelled": "任务已取消",
}
_CARD_DISCORD_COLORS: dict[str, int] = {
    "accepted": 0x10B981,
    "ready_to_accept": 0x4F46E5,
    "review_blocked": 0xF59E0B,
    "failed": 0xEF4444,
    "cancelled": 0x64748B,
}
_CARD_ENUM_TOKENS = tuple(sorted((
    "ready_to_accept", "review_blocked", "task_accepted", "task_failed",
    "approval_required", "pending_approval", "collect_ready", "workbench_sync",
    "in_progress", "blocked_failed", "accepted", "cancelled", "failed",
    "running", "queued", "verifying",
), key=len, reverse=True))
_CARD_ENUM_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:" + "|".join(_CARD_ENUM_TOKENS) + r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def detect_webhook_provider(webhook_url: str) -> str:
    try:
        parsed = urlsplit(str(webhook_url or ""))
    except ValueError:
        return "generic"
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    path = parsed.path or ""
    if host in ("hooks.slack.com", "hooks.gov.slack.com") and path.startswith("/services/"):
        return "slack"
    if host in ("discord.com", "discordapp.com") and path.startswith("/api/webhooks/"):
        return "discord"
    if (
        host in ("feishu.cn", "larksuite.com")
        or host.endswith(".feishu.cn")
        or host.endswith(".larksuite.com")
    ) and path.startswith("/open-apis/bot/v2/hook/"):
        return "feishu"
    return "generic"


def _card_text(raw: Any, *, max_len: int, single_line: bool = True) -> str:
    text = redact_secrets_only(str(raw or "").replace("\x00", "")).strip()
    if single_line:
        text = " ".join(text.split())
    else:
        text = "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())
    text = _CARD_ENUM_RE.sub(
        lambda m: _CARD_STATUS_LABELS.get(m.group(0).lower(), "处理中"),
        text,
    )
    if len(text) > max_len:
        text = text[: max(1, max_len - 1)].rstrip() + "…"
    return text


def _card_is_status_only(text: str) -> bool:
    stripped = text.strip().strip("`'\"").rstrip("。.!！")
    for prefix in ("状态已更新为", "状态更新为", "当前状态", "任务状态", "状态", "status"):
        if stripped.lower().startswith(prefix.lower()):
            stripped = stripped[len(prefix):].lstrip(" :：=为").strip().strip("`'\"").rstrip("。.!！")
            break
    return any(stripped.lower() == tok.lower() for tok in _CARD_ENUM_TOKENS)


def _card_context_fields(payload: Mapping[str, Any]) -> dict[str, str]:
    status_key = str(payload.get("status") or "").strip().lower()
    status_label = _CARD_STATUS_LABELS.get(status_key, "任务通知")
    task_ref = _card_text(payload.get("taskRef") or payload.get("taskId") or "", max_len=80)
    project = _card_text(
        payload.get("projectName") or payload.get("project_name")
        or payload.get("projectId") or payload.get("project") or "Team Up",
        max_len=60,
    ) or "Team Up"
    title = _card_text(payload.get("title") or payload.get("runTitle") or "", max_len=100)
    if not title or title == task_ref:
        title = "任务状态更新"

    goal = _card_text(
        payload.get("goalSummary") or payload.get("goal_summary")
        or payload.get("goal") or payload.get("objective") or "",
        max_len=600,
        single_line=False,
    )
    raw_conclusion = str(payload.get("conclusion") or payload.get("summary") or payload.get("text") or payload.get("reason") or "").strip()
    conclusion = _card_text(raw_conclusion, max_len=1000, single_line=False)
    if not conclusion or _card_is_status_only(raw_conclusion) or conclusion == status_label:
        conclusion = _CARD_STATUS_CONCLUSIONS.get(status_key, "任务状态已更新，请查看详情")

    summary = f"[{status_label}] {project} · {title}"
    summary = summary if len(summary) <= 240 else summary[:239].rstrip() + "…"

    assistants_raw = payload.get("participantsSummary") or payload.get("assistants") or payload.get("participants") or payload.get("roles")
    assistants = ""
    if isinstance(assistants_raw, str) or type(assistants_raw) is int:
        assistants = _card_text(assistants_raw, max_len=200)
    elif isinstance(assistants_raw, Mapping):
        roles = assistants_raw.get("roles") or assistants_raw.get("participants") or assistants_raw.get("assistants") or []
        if isinstance(roles, (list, tuple)):
            assistants = _card_text("、".join(str(r) for r in roles if r), max_len=200)
    elif isinstance(assistants_raw, (list, tuple)):
        assistants = _card_text("、".join(str(r) for r in assistants_raw if r), max_len=200)
    if not assistants:
        assistants = "—"

    stats: dict[str, Any] = {}
    for key in ("diffStats", "diff", "changes"):
        if isinstance(payload.get(key), Mapping):
            stats.update(payload[key])
    stats.update({k: v for k, v in payload.items() if k in (
        "files", "fileCount", "changedFileCount", "filesChanged",
        "additions", "insertions", "add", "deletions", "del",
    )})
    files_val = next((stats[k] for k in ("files", "fileCount", "changedFileCount", "filesChanged") if type(stats.get(k)) is int), None)
    adds_val = next((stats[k] for k in ("additions", "insertions", "add") if type(stats.get(k)) is int), 0)
    dels_val = next((stats[k] for k in ("deletions", "del") if type(stats.get(k)) is int), 0)
    changes = f"{files_val} 个文件（+{adds_val}/-{dels_val}）" if files_val is not None else "—"

    cache_raw = next(
        (payload[k] for k in ("cacheHitRate", "cacheHitRatio", "cache_hit_rate") if isinstance(payload.get(k), (int, float)) and not isinstance(payload.get(k), bool)),
        None,
    )
    cache_text = ""
    if cache_raw is not None:
        try:
            rate = float(cache_raw)
        except (TypeError, ValueError, OverflowError):
            rate = float("nan")
        if math.isfinite(rate):
            pct = rate * 100.0 if 0.0 <= rate <= 1.0 else rate
            cache_text = f"{pct:.1f}".removesuffix(".0") + "%"

    return {
        "summary": summary,
        "status_label": status_label,
        "task_ref": task_ref or "—",
        "project": project,
        "title": title,
        "goal": goal,
        "conclusion": conclusion,
        "assistants": assistants,
        "changes": changes,
        "cache": cache_text,
    }


def _slack_mrkdwn_escape(text: Any) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_slack_card_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    c = _card_context_fields(payload)
    header_text = c["summary"][:150]
    body_parts: list[str] = []
    if c["goal"]:
        body_parts.append(f"*目标*：{_slack_mrkdwn_escape(c['goal'])}")
    body_parts.append(f"*结论*：{_slack_mrkdwn_escape(c['conclusion'])}")
    section_text = "\n".join(body_parts)[:2900]
    fields = [
        {"type": "mrkdwn", "text": f"*状态*\n{_slack_mrkdwn_escape(c['status_label'])}"},
        {"type": "mrkdwn", "text": f"*参与助手*\n{_slack_mrkdwn_escape(c['assistants'][:1800])}"},
        {"type": "mrkdwn", "text": f"*改动文件*\n{_slack_mrkdwn_escape(c['changes'])}"},
    ]
    if c["cache"]:
        fields.append({"type": "mrkdwn", "text": f"*缓存命中率*\n{_slack_mrkdwn_escape(c['cache'])}"})
    return {
        "text": _slack_mrkdwn_escape(header_text),
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": header_text, "emoji": True}},
            {"type": "section", "text": {"type": "mrkdwn", "text": section_text}},
            {"type": "section", "fields": fields},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": f"任务编号 · {_slack_mrkdwn_escape(c['task_ref'])}"}]},
        ],
    }


def build_discord_embed_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    c = _card_context_fields(payload)
    status_key = str(payload.get("status") or "").strip().lower()
    desc_parts: list[str] = []
    if c["goal"]:
        desc_parts.append(f"**目标**：{c['goal']}")
    desc_parts.append(f"**结论**：{c['conclusion']}")
    fields = [
        {"name": "状态", "value": c["status_label"], "inline": True},
        {"name": "参与助手", "value": c["assistants"][:1000], "inline": True},
        {"name": "改动文件", "value": c["changes"][:1000], "inline": True},
    ]
    if c["cache"]:
        fields.append({"name": "缓存命中率", "value": c["cache"], "inline": True})
    return {
        "content": c["summary"],
        "allowed_mentions": {"parse": []},
        "embeds": [
            {
                "color": _CARD_DISCORD_COLORS.get(status_key, 0x4F46E5),
                "title": c["summary"][:256],
                "description": "\n".join(desc_parts)[:4000],
                "fields": fields,
                "footer": {"text": f"Team Up · {c['task_ref']}"[:2000]},
            }
        ],
    }


def _format_webhook_body(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    provider = detect_webhook_provider(url)
    if provider == "slack":
        return build_slack_card_payload(payload)
    if provider == "discord":
        return build_discord_embed_payload(payload)
    if provider == "feishu" or _is_feishu_webhook(url):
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


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that dials a pre-validated IP while preserving Host header."""

    def __init__(self, host: str, port: int | None = None, *, pinned_ip: str, **kwargs: Any) -> None:
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._pinned_ip, self.port),
            self.timeout,
            self.source_address,
        )
        if self._tunnel_host:
            self._tunnel()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that dials a pre-validated IP while preserving TLS SNI and cert verification."""

    def __init__(self, host: str, port: int | None = None, *, pinned_ip: str, **kwargs: Any) -> None:
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        sock = socket.create_connection(
            (self._pinned_ip, self.port),
            self.timeout,
            self.source_address,
        )
        if self._tunnel_host:
            self.sock = sock
            self._tunnel()
            server_hostname = self._tunnel_host
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, pinned_ip: str) -> None:
        super().__init__()
        self._pinned_ip = pinned_ip

    def http_open(self, req: urllib.request.Request) -> Any:
        pinned_ip = self._pinned_ip
        return self.do_open(
            lambda host, **kwargs: _PinnedHTTPConnection(host, pinned_ip=pinned_ip, **kwargs),
            req,
        )


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned_ip: str, context: ssl.SSLContext | None = None) -> None:
        super().__init__(context=context or ssl.create_default_context())
        self._pinned_ip = pinned_ip

    def https_open(self, req: urllib.request.Request) -> Any:
        pinned_ip = self._pinned_ip
        return self.do_open(
            lambda host, **kwargs: _PinnedHTTPSConnection(host, pinned_ip=pinned_ip, **kwargs),
            req,
            context=self._context,
        )


def _default_http_post(url: str, body: dict[str, Any]) -> None:
    resolved_ips = _assert_safe_resolved_host(url)
    pinned_ip = resolved_ips[0]
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedHTTPHandler(pinned_ip),
        _PinnedHTTPSHandler(pinned_ip),
        _NoRedirectHandler(),
    )
    with opener.open(req, timeout=10.0) as resp:
        raw_resp = resp.read(8192)
    if _is_feishu_webhook(url):
        try:
            parsed_resp = json.loads(raw_resp.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError("feishu_webhook_invalid_json_response") from exc
        if not isinstance(parsed_resp, dict):
            raise RuntimeError("feishu_webhook_invalid_json_response")
        present_keys = [key for key in ("code", "StatusCode") if key in parsed_resp]
        if not present_keys:
            raise RuntimeError("feishu_webhook_missing_code")
        for key in present_keys:
            val = parsed_resp[key]
            if type(val) is not int or val != 0:
                raise RuntimeError(f"feishu_webhook_business_error:{key}")
        if len(present_keys) == 2 and parsed_resp["code"] != parsed_resp["StatusCode"]:
            raise RuntimeError("feishu_webhook_conflicting_codes")


def _sanitize_bridge_message(raw: str, *, max_bytes: int = 4096) -> str:
    clean = str(raw or "").replace("\x00", "").replace("[PEER_MSG", "[PEER-MSG")
    encoded = clean.encode("utf-8")
    if len(encoded) <= max_bytes:
        return clean
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _build_handoff_markdown(payload: dict[str, Any]) -> str:
    task_ref = redact_secrets_only(str(payload.get("taskRef") or ""))
    project_id = redact_secrets_only(str(payload.get("projectId") or ""))
    status = redact_secrets_only(str(payload.get("status") or ""))
    title = redact_secrets_only(str(payload.get("title") or ""))
    summary = redact_secrets_only(str(payload.get("summary") or ""))
    ts = redact_secrets_only(str(payload.get("ts") or ""))
    lines = [
        f"# Team Up Terminal Notification: {task_ref}",
        "",
        f"- **Task**: `{task_ref}`",
        f"- **Project**: `{project_id}`",
        f"- **Status**: `{status}`",
        f"- **Timestamp**: `{ts}`",
    ]
    if title:
        lines.append(f"- **Title**: {title}")
    if summary:
        lines.extend(["", "## Summary", "", summary])
    return "\n".join(lines)[:_HANDOFF_MAX_CHARS] + "\n"


def _default_bridge_sender(
    alias: str,
    payload: dict[str, Any],
    *,
    data_root: Path | None = None,
) -> None:
    raw_script = str(os.environ.get("TEAMUP_PEER_BRIDGE_SCRIPT") or "").strip()
    if not raw_script:
        raise RuntimeError("bridge_script_missing")
    script_path = Path(raw_script).expanduser()
    if script_path.suffix.lower() != ".py" or not script_path.is_file():
        raise RuntimeError("bridge_script_missing")
    delivery_id = f"notify-{uuid.uuid4().hex[:16]}"
    handoff_dir = (
        (Path(data_root) / "notify-handoffs").resolve()
        if data_root is not None
        else (Path(tempfile.gettempdir()) / "teamup-notify-handoffs").resolve()
    )
    handoff_dir.mkdir(parents=True, exist_ok=True)
    handoff_path = handoff_dir / f"{delivery_id}.md"
    handoff_path.write_text(_build_handoff_markdown(payload), encoding="utf-8")
    msg = _sanitize_bridge_message(redact_secrets_only(json.dumps(payload, ensure_ascii=False)))
    from . import resolve_python_executable
    proc = subprocess.run(
        [
            resolve_python_executable(),
            "-B",
            str(script_path),
            "send-to-ag",
            "--target",
            alias,
            "--delivery-id",
            delivery_id,
            "--message",
            msg,
            "--handoff",
            str(handoff_path),
            "--mode",
            "NO_REPLY",
        ],
        shell=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
        **windows_no_window_kwargs(),
    )
    rc = int(getattr(proc, "returncode", 0) or 0)
    if rc != 0:
        raise RuntimeError(f"bridge_sender_failed:{rc}")


class TerminalNotifyService:
    """Asynchronous, idempotent terminal task notification dispatcher."""

    def __init__(
        self,
        store: Any,
        *,
        http_post: Callable[[str, dict[str, Any]], Any] | None = None,
        bridge_sender: Callable[[str, dict[str, Any]], Any] | None = None,
        data_root: Path | str | None = None,
        enabled: bool = True,
        max_retries: int = 2,
        retry_delay_sec: float = 0.02,
    ) -> None:
        self.store = store
        self._data_root = Path(data_root) if data_root is not None else None
        self._http_post = http_post or _default_http_post
        if bridge_sender is not None:
            self._bridge_sender = bridge_sender
        else:
            self._bridge_sender = lambda alias, payload: _default_bridge_sender(
                alias,
                payload,
                data_root=self._data_root,
            )
        self.enabled = bool(enabled)
        self._max_retries = max(0, int(max_retries))
        self._retry_delay_sec = max(0.0, float(retry_delay_sec))
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=64)
        self._cond = threading.Condition()
        self._pending = 0
        self._stopped = False
        self._worker = threading.Thread(
            target=self._run_loop,
            name="teamupd-terminal-notify",
            daemon=True,
        )
        self._worker.start()

    def _release_slot(self, task_ref: str, dedup_key: str) -> None:
        release_fn = getattr(self.store, "release_terminal_notify_slot", None)
        if callable(release_fn):
            try:
                release_fn(task_ref, dedup_key)
            except Exception:
                pass

    def _resolve_status_and_detail(
        self,
        ev: dict[str, Any],
        task_ref: str,
    ) -> tuple[str | None, dict[str, Any] | None]:
        kind = str(ev.get("kind") or "").strip().lower()
        if kind not in _TERMINAL_TRIGGER_KINDS:
            return None, None
        meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
        explicit_meta_status = str(meta.get("status") or "").strip().lower()
        if kind == "workbench_sync":
            action = str(meta.get("action") or "").strip().lower()
            if action in _ADMIN_WORKBENCH_ACTIONS and explicit_meta_status not in TERMINAL_NOTIFY_STATUSES:
                return None, None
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
        if kind == "artifact_accepted":
            return "accepted", detail
        for cand in (
            meta.get("status"),
            meta.get("runStatus"),
            meta.get("terminalState"),
            (detail or {}).get("status"),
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
        with self._cond:
            if self._stopped:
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

        meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
        raw_iv = (detail or {}).get("issueVersion")
        if raw_iv is None:
            raw_iv = meta.get("issueVersion")
        try:
            issue_version = max(1, int(raw_iv if raw_iv is not None else 1))
        except (TypeError, ValueError):
            issue_version = 1

        has_event_epoch = "notifyEpoch" in meta and meta.get("notifyEpoch") is not None
        raw_epoch = meta.get("notifyEpoch") if has_event_epoch else (detail or {}).get("notifyEpoch")
        try:
            notify_epoch = max(1, int(raw_epoch if raw_epoch is not None else 1))
        except (TypeError, ValueError):
            notify_epoch = 1

        base_key = (
            f"{status}:e{notify_epoch}:v{issue_version}"
            if status in _RETRYABLE_NOTIFY_STATUSES
            else status
        )

        channels: list[tuple[str, str]] = []
        url = cfg.get("webhookUrl")
        if isinstance(url, str) and url:
            channels.append(("webhook", f"{base_key}::webhook"))
        alias = cfg.get("bridgeAlias")
        if isinstance(alias, str) and alias:
            channels.append(("bridge", f"{base_key}::bridge"))
        if not channels:
            return

        claim_fn = getattr(self.store, "claim_terminal_notify_slot", None)
        claimed_slots: dict[str, str] = {}
        expected_epoch_arg: int | None = notify_epoch if has_event_epoch else None
        expected_status_arg: str | None = status
        if callable(claim_fn):
            for ch_name, ch_key in channels:
                try:
                    try:
                        ok_claim = claim_fn(
                            task_ref,
                            ch_key,
                            expected_epoch=expected_epoch_arg,
                            expected_status=expected_status_arg,
                        )
                    except TypeError:
                        ok_claim = claim_fn(task_ref, ch_key)
                except Exception:
                    ok_claim = False
                if ok_claim:
                    claimed_slots[ch_name] = ch_key
            if not claimed_slots:
                return
        else:
            for ch_name, ch_key in channels:
                claimed_slots[ch_name] = ch_key

        delivery_cfg: dict[str, Any] = {}
        if "webhook" in claimed_slots and isinstance(url, str) and url:
            delivery_cfg["webhookUrl"] = url
        if "bridge" in claimed_slots and isinstance(alias, str) and alias:
            delivery_cfg["bridgeAlias"] = alias
        if not delivery_cfg:
            for ch_key in claimed_slots.values():
                self._release_slot(task_ref, ch_key)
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
            "notifyEpoch": notify_epoch,
        }
        with self._cond:
            if self._stopped:
                for ch_key in claimed_slots.values():
                    self._release_slot(task_ref, ch_key)
                return
            try:
                self._queue.put_nowait((delivery_cfg, payload, task_ref, claimed_slots, notify_epoch, status))
            except queue.Full:
                for ch_key in claimed_slots.values():
                    self._release_slot(task_ref, ch_key)
                return
            self._pending += 1

    def _is_delivery_current(self, task_ref: str, event_epoch: Any, event_status: Any) -> bool:
        if not task_ref or event_epoch is None or not event_status:
            return True
        try:
            exp_epoch = max(1, int(event_epoch))
        except (TypeError, ValueError):
            return False
        exp_status = str(event_status or "").strip().lower()
        status_map = {
            "ready_to_accept": "ready_to_accept",
            "review_blocked": "ready_to_accept",
            "failed": "failed",
            "accepted": "accepted",
            "cancelled": "cancelled",
        }
        expected_run_status = status_map.get(exp_status)
        read_ctx = getattr(self.store, "_read", None)
        if callable(read_ctx):
            try:
                with read_ctx() as conn:
                    row = conn.execute(
                        "SELECT status, COALESCE(notify_epoch, 1) AS notify_epoch FROM runs WHERE task_ref = ?",
                        (task_ref,),
                    ).fetchone()
            except Exception:
                return False
            if row is None:
                return False
            cur_epoch = max(1, int(row["notify_epoch"] or 1))
            cur_status = str(row["status"] or "").strip().lower()
        else:
            get_detail = getattr(self.store, "get_run_detail", None)
            if not callable(get_detail):
                return True
            try:
                detail = get_detail(task_ref)
            except Exception:
                return False
            if not isinstance(detail, dict):
                return False
            try:
                cur_epoch = max(1, int(detail.get("notifyEpoch") or 1))
            except (TypeError, ValueError):
                return False
            cur_status = str(detail.get("status") or "").strip().lower()
        if cur_epoch != exp_epoch:
            return False
        if expected_run_status is not None and cur_status != expected_run_status:
            return False
        return True

    def _run_with_retries(self, fn: Callable[[], Any], should_send: Callable[[], bool] | None = None) -> bool:
        attempts = 1 + self._max_retries
        for idx in range(attempts):
            if should_send is not None and not should_send():
                return False
            try:
                fn()
                return True
            except Exception:
                if idx + 1 >= attempts:
                    return False
                with self._cond:
                    if self._stopped:
                        return False
                if self._retry_delay_sec > 0:
                    time.sleep(self._retry_delay_sec)
        return False

    def _deliver(
        self,
        cfg: dict[str, Any],
        payload: dict[str, Any],
        *,
        task_ref: str = "",
        claimed_slots: dict[str, str] | None = None,
        event_epoch: Any = None,
        event_status: Any = None,
    ) -> None:
        slots = claimed_slots if isinstance(claimed_slots, dict) else {}
        if event_epoch is None and isinstance(payload, dict):
            event_epoch = payload.get("notifyEpoch")
        if not event_status and isinstance(payload, dict):
            event_status = payload.get("status")

        def _still_current() -> bool:
            return self._is_delivery_current(task_ref, event_epoch, event_status)

        url = cfg.get("webhookUrl")
        if isinstance(url, str) and url:
            def _send_webhook() -> None:
                body = _format_webhook_body(url, payload)
                self._http_post(url, body)

            if not self._run_with_retries(_send_webhook, should_send=_still_current):
                wh_key = slots.get("webhook")
                if task_ref and wh_key:
                    self._release_slot(task_ref, wh_key)
        alias = cfg.get("bridgeAlias")
        if isinstance(alias, str) and alias:
            def _send_bridge() -> None:
                self._bridge_sender(alias, dict(payload))

            if not self._run_with_retries(_send_bridge, should_send=_still_current):
                br_key = slots.get("bridge")
                if task_ref and br_key:
                    self._release_slot(task_ref, br_key)

    def _run_loop(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                with self._cond:
                    if self._stopped:
                        self._cond.notify_all()
                        return
                continue
            if item is None:
                with self._cond:
                    self._cond.notify_all()
                return
            event_epoch = None
            event_status = None
            if isinstance(item, tuple) and len(item) == 6:
                cfg, payload, task_ref, claimed_slots, event_epoch, event_status = item
            elif isinstance(item, tuple) and len(item) == 4:
                cfg, payload, task_ref, claimed_slots = item
            elif isinstance(item, tuple) and len(item) == 2:
                cfg, payload = item
                task_ref = str(payload.get("taskRef") or "") if isinstance(payload, dict) else ""
                claimed_slots = {}
            else:
                cfg, payload, task_ref, claimed_slots = {}, {}, "", {}
            try:
                if not self._is_delivery_current(task_ref, event_epoch, event_status):
                    for ch_key in (claimed_slots or {}).values():
                        if task_ref and ch_key:
                            self._release_slot(task_ref, ch_key)
                else:
                    self._deliver(
                        cfg,
                        payload,
                        task_ref=task_ref,
                        claimed_slots=claimed_slots,
                        event_epoch=event_epoch,
                        event_status=event_status,
                    )
            except Exception:
                pass
            finally:
                with self._cond:
                    self._pending = max(0, self._pending - 1)
                    if self._pending == 0 or self._stopped:
                        self._cond.notify_all()

    def flush(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while self._pending > 0:
                if self._stopped and not self._worker.is_alive():
                    return False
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
            self._cond.notify_all()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._worker.is_alive():
            self._worker.join(timeout=max(0.0, float(timeout)))
        with self._cond:
            self._cond.notify_all()
