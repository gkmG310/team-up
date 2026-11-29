"""三端适配器。

- SelfAdapter：Codex 主会话自己执行一支，不做跨进程投递。
- SyntheticAdapter：开发/演示用合成宿主（本地 JSON），会给出该消息自己的回执。
- HostBridgeAdapter：Dchange/Kimi 原桌面定向投递的真实传输协议（本机 HTTP 桥）。

HostBridge 协议（v1，仅回环）：
- 清单 config/<role>.bridge.json：host/account/workspace/session_id/base_url/token_file/capabilities
- POST /deliver  {"task_id","role","attempt_no","dispatch_id","delivery_id","kind","body",...}
  → {"state":"delivered|queued|unknown|blocked|failed","delivery_id",...,"receipt":{...}}
- GET  /receipt/<delivery_id> → {"state":"delivered|not_delivered|unknown","receipt":{...}}
- POST /stop     {"task_id","attempt_no"} → {"state":"confirmed|unconfirmed","detail"}
- 回执必须包含 delivery_id/host/session_id/observed_at；否则视为待核，不当作送达。
连接失败（未监听）→ blocked；已连接但超时/中断 → unknown（可能已送达，只能读回）。
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROLES = ("codex", "dsh", "kimi")
REQUIRED_EVIDENCE_KEYS = ("method", "checked_at", "host_version", "session_id", "host")
EVIDENCE_MAX_AGE_HOURS = 24
REAL_DELIVERY_ENV = "TRISESSION_ALLOW_REAL_DELIVERY"
BRIDGE_TIMEOUT = float(os.environ.get("TRISESSION_BRIDGE_TIMEOUT", "10"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _plus_ms(value: str, milliseconds: int) -> str:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (parsed + timedelta(milliseconds=milliseconds)).isoformat(timespec="milliseconds")


def _parse_time(text: str) -> datetime | None:
    value = str(text or "").strip().replace("Z", "+00:00")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if parsed > datetime.now(timezone.utc) + timedelta(minutes=5):
        return None
    return parsed


class Adapter:
    role = ""

    def probe(self, binding: dict[str, Any]) -> list[str]:
        raise NotImplementedError

    def deliver(self, envelope: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def poll(self, envelope: dict[str, Any]) -> dict[str, Any]:
        return {"state": "queued", "detail": "适配器未实现 poll"}

    def verify(self, envelope: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def stop(self, envelope: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Codex 自执行
# ---------------------------------------------------------------------------

class SelfAdapter(Adapter):
    def __init__(self, role: str = "codex"):
        self.role = role

    @staticmethod
    def _receipt(envelope: dict[str, Any]) -> dict[str, Any]:
        delivery_id = str(envelope.get("delivery_id") or envelope.get("dispatch_id") or "")
        return {"receipt_id": f"SELF-{delivery_id}", "delivery_id": delivery_id,
                "host": str(envelope.get("host") or ""),
                "session_id": str(envelope.get("session_id") or ""),
                "observed_at": _now(), "evidence": {"mode": "self"}}

    def probe(self, binding: dict[str, Any]) -> list[str]:
        return [] if binding.get("verified") in ("1", 1) else ["codex 自身分支无需外部投递"]

    def deliver(self, envelope: dict[str, Any]) -> dict[str, Any]:
        return {"state": "delivered", "delivery_id": envelope.get("delivery_id") or envelope.get("dispatch_id", ""),
                "detail": "self-executed（Codex 主会话自行执行该分支）",
                "receipt": self._receipt(envelope)}

    def poll(self, envelope: dict[str, Any]) -> dict[str, Any]:
        return {"state": "delivered", "delivery_id": envelope.get("delivery_id") or envelope.get("dispatch_id", ""),
                "receipt": self._receipt(envelope)}

    def verify(self, envelope: dict[str, Any]) -> dict[str, Any]:
        return {"state": "delivered", "delivery_id": envelope.get("delivery_id") or envelope.get("dispatch_id", ""),
                "receipt": self._receipt(envelope)}

    def stop(self, envelope: dict[str, Any]) -> dict[str, Any]:
        # 真实模式下严禁本地 SelfAdapter 自行推定或合成停写读回，必须由经认证的独立观察者提供
        if str(envelope.get("source") or "").strip().lower() == "real":
            return {
                "state": "unconfirmed",
                "detail": "真实模式下本地 SelfAdapter 无独立可信停写读回，保留原写锁（BLOCKED）",
            }
        now = _now()
        key = str(envelope.get("dispatch_id") or envelope.get("attempt_no"))
        scope = {"taskId": str(envelope.get("task_id") or ""),
                 "role": str(envelope.get("role") or ""),
                 "attemptId": str(envelope.get("attempt_no") or ""),
                 "host": str(envelope.get("host") or ""),
                 "sessionId": str(envelope.get("session_id") or "")}
        return {"state": "confirmed", "detail": "self-executed（仅合成模式）",
                "evidence": {"hostEventId": "SELF-STOP-" + hashlib.sha256(key.encode()).hexdigest()[:8].upper(),
                             "stoppedAt": now, **scope,
                             "bindingGeneration": str(envelope.get("binding_generation") or "0"),
                             "observerType": "local_self",
                             "childrenEventId": "SELF-CH-" + hashlib.sha256((key + ":c").encode()).hexdigest()[:8].upper(),
                             "childrenStoppedAt": _plus_ms(now, 1),
                             "pendingWritesEvidence": {
                                 "eventId": "SELF-RB-" + hashlib.sha256((key + ":r").encode()).hexdigest()[:8].upper(),
                                 "checkedAt": _plus_ms(now, 2), "pendingWrites": 0, **scope},
                             "expectedSubtaskIds": ["self-child"],
                             "children": [{"id": "self-child",
                                           "eventId": "SELF-CH1-" + hashlib.sha256((key + ":c1").encode()).hexdigest()[:8].upper(),
                                           **scope, "stoppedAt": _plus_ms(now, 1)}]}}


# ---------------------------------------------------------------------------
# 合成宿主（开发/演示）
# ---------------------------------------------------------------------------

class SyntheticAdapter(Adapter):
    def __init__(self, role: str, root: Path):
        self.role = role
        self.root = Path(root)
        self.dir = self.root / "synthetic"
        self.path = self.dir / f"{role}.json"

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"status": "idle", "unknown_once": False, "delivered": [], "messages": [],
                    "stopped": [], "log": [], "host": "", "session_id": ""}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        for key, default in (("status", "idle"), ("unknown_once", False), ("delivered", []),
                             ("messages", []), ("stopped", []), ("log", []),
                             ("host", ""), ("session_id", "")):
            data.setdefault(key, default)
        return data

    def _save(self, data: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _receipt(self, envelope: dict[str, Any]) -> dict[str, Any]:
        delivery_id = str(envelope.get("delivery_id") or envelope.get("dispatch_id") or "")
        host = str(envelope.get("host") or self._load().get("host") or f"{self.role}-desktop")
        session_id = str(envelope.get("session_id") or self._load().get("session_id") or "")
        return {"receipt_id": f"SIM-{delivery_id}", "delivery_id": delivery_id,
                "host": host, "session_id": session_id, "observed_at": _now(),
                "evidence": {"mode": "synthetic"}}

    def probe(self, binding: dict[str, Any]) -> list[str]:
        if not binding:
            return [f"{self.role} 未登记绑定"]
        if str(binding.get("verified")) not in ("1", "True", "true"):
            return [f"{self.role} 宿主证据未核验（合成模式也要求绑定已登记）"]
        return []

    def deliver(self, envelope: dict[str, Any]) -> dict[str, Any]:
        data = self._load()
        expected_host = str(data.get("host") or "")
        expected_session = str(data.get("session_id") or "")
        if expected_host and str(envelope.get("host") or "") != expected_host:
            return {"state": "blocked", "detail": f"错宿主：期望 {expected_host}"}
        if expected_session and str(envelope.get("session_id") or "") != expected_session:
            return {"state": "blocked", "detail": f"错会话：期望 {expected_session}"}
        if envelope.get("kind") == "message" and not envelope.get("delivery_id"):
            return {"state": "blocked", "detail": "消息缺少 delivery_id，拒绝投递"}
        state = str(data.get("status") or "idle")
        delivery_id = str(envelope.get("delivery_id") or envelope.get("dispatch_id") or "")
        if state == "offline":
            return {"state": "blocked", "detail": "合成宿主离线（offline）"}
        if data.get("unknown_once"):
            data["unknown_once"] = False
            data.setdefault("log", []).append({"ts": _now(), "event": "unknown", "delivery": delivery_id})
            self._save(data)
            return {"state": "unknown", "detail": "合成注入：投递结果未知，需读回核实",
                    "delivery_id": delivery_id}
        if state == "busy":
            data.setdefault("log", []).append({"ts": _now(), "event": "queued", "delivery": delivery_id})
            self._save(data)
            return {"state": "queued", "detail": "合成宿主忙，已排队", "delivery_id": delivery_id}
        bucket = "messages" if envelope.get("kind") == "message" else "delivered"
        key = str(envelope.get("msg_id") or delivery_id)
        if key not in data[bucket]:
            data[bucket].append(key)
        data.setdefault("log", []).append({"ts": _now(), "event": "delivered",
                                           "delivery": delivery_id, "kind": envelope.get("kind")})
        self._save(data)
        return {"state": "delivered", "detail": "合成投递成功", "delivery_id": delivery_id,
                "receipt": self._receipt(envelope)}

    def poll(self, envelope: dict[str, Any]) -> dict[str, Any]:
        data = self._load()
        delivery_id = str(envelope.get("delivery_id") or envelope.get("dispatch_id") or "")
        if str(data.get("status")) == "offline":
            return {"state": "blocked", "detail": "合成宿主离线（offline）"}
        if str(data.get("status")) == "busy":
            return {"state": "queued", "detail": "合成宿主仍忙"}
        bucket = "messages" if envelope.get("kind") == "message" else "delivered"
        key = str(envelope.get("msg_id") or delivery_id)
        if key not in data[bucket]:
            data[bucket].append(key)
            data.setdefault("log", []).append({"ts": _now(), "event": "delivered-after-poll",
                                               "delivery": delivery_id})
            self._save(data)
        return {"state": "delivered", "detail": "排队后投递成功", "delivery_id": delivery_id,
                "receipt": self._receipt(envelope)}

    def verify(self, envelope: dict[str, Any]) -> dict[str, Any]:
        data = self._load()
        delivery_id = str(envelope.get("delivery_id") or envelope.get("dispatch_id") or "")
        bucket = "messages" if envelope.get("kind") == "message" else "delivered"
        key = str(envelope.get("msg_id") or delivery_id)
        if key in data[bucket]:
            return {"state": "delivered", "detail": "合成读回：已送达", "delivery_id": delivery_id,
                    "receipt": self._receipt(envelope)}
        return {"state": "not_delivered", "detail": "合成读回：未找到送达记录"}

    def stop(self, envelope: dict[str, Any]) -> dict[str, Any]:
        key = f"{envelope.get('task_id')}/{envelope.get('role')}/a{envelope.get('attempt_no')}"
        alt_key = f"{envelope.get('task_id')}/{self.role}/a{envelope.get('attempt_no')}"
        data = self._load()
        if key in data["stopped"] or alt_key in data["stopped"]:
            now = _now()
            scope = {"taskId": str(envelope.get("task_id") or ""),
                     "role": str(envelope.get("role") or ""),
                     "attemptId": str(envelope.get("attempt_no") or ""),
                     "host": str(envelope.get("host") or ""),
                     "sessionId": str(envelope.get("session_id") or "")}
            return {"state": "confirmed", "detail": f"合成停写确认：{key}",
                    "evidence": {"hostEventId": "SIM-STOP-" + hashlib.sha256(key.encode()).hexdigest()[:8].upper(),
                                 "stoppedAt": now, **scope,
                                 "bindingGeneration": str(envelope.get("binding_generation") or "0"),
                                 "observerType": "synthetic_adapter",
                                 "childrenEventId": "SIM-CH-" + hashlib.sha256((key + ":c").encode()).hexdigest()[:8].upper(),
                                 "childrenStoppedAt": _plus_ms(now, 1),
                                 "pendingWritesEvidence": {
                                     "eventId": "SIM-RB-" + hashlib.sha256((key + ":r").encode()).hexdigest()[:8].upper(),
                                     "checkedAt": _plus_ms(now, 2), "pendingWrites": 0, **scope},
                                 "expectedSubtaskIds": ["synthetic-child"],
                             "children": [{"id": "synthetic-child",
                                           "eventId": "SIM-CH-" + hashlib.sha256((key + ":c1").encode()).hexdigest()[:8].upper(),
                                           **scope, "stoppedAt": _plus_ms(now, 1)}]}}
        return {"state": "unconfirmed", "detail": f"合成未确认停写：{key}"}

    # ---- 夹具注入 ----
    def set_status(self, status: str) -> None:
        data = self._load()
        data["status"] = status
        self._save(data)

    def inject_unknown(self) -> None:
        data = self._load()
        data["unknown_once"] = True
        self._save(data)

    def set_expectation(self, *, host: str = "", session_id: str = "") -> None:
        data = self._load()
        if host:
            data["host"] = host
        if session_id:
            data["session_id"] = session_id
        self._save(data)

    def mark_stopped(self, task_id: str, attempt_no: int) -> None:
        data = self._load()
        key = f"{task_id}/{self.role}/a{attempt_no}"
        if key not in data["stopped"]:
            data["stopped"].append(key)
        self._save(data)

    def snapshot(self) -> dict[str, Any]:
        return self._load()


# ---------------------------------------------------------------------------
# 原桌面桥接传输（真实）
# ---------------------------------------------------------------------------

class HostBridgeAdapter(Adapter):
    def __init__(self, role: str, config_dir: Path, *, require_tls: bool = False):
        self.role = role
        self.config_dir = Path(config_dir)
        self.require_tls = require_tls

    def _tls_config(self, manifest: dict[str, Any]) -> tuple[str, int, Path, str]:
        parsed = urlparse(str(manifest.get("base_url") or ""))
        pin = manifest.get("expected_cert_sha256")
        cert = manifest.get("tls_cert_file")
        if (parsed.scheme != "https" or parsed.hostname != "127.0.0.1" or not parsed.port
                or parsed.username or parsed.password or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment or not isinstance(pin, str)
                or not re.fullmatch(r"[a-f0-9]{64}", pin) or not isinstance(cert, str) or not cert):
            raise ValueError("shared DSH requires pinned loopback TLS")
        path = Path(cert)
        if not path.is_absolute():
            path = self.config_dir / path
        path = path.resolve(strict=True)
        if not path.is_relative_to(self.config_dir.resolve()) or not path.is_file():
            raise ValueError("TLS certificate is outside the protected configuration")
        return parsed.hostname, parsed.port, path, pin

    def _manifest(self) -> dict[str, Any]:
        path = self.config_dir / f"{self.role}.bridge.json"
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _manifest_gaps(self) -> list[str]:
        manifest = self._manifest()
        if not manifest:
            return [f"{self.role} 缺少桥接清单 {self.role}.bridge.json"]
        gaps = []
        for key in ("host", "account", "workspace", "session_id", "base_url"):
            if not str(manifest.get(key) or "").strip():
                gaps.append(f"{self.role} 桥接清单缺少 {key}")
        caps = manifest.get("capabilities") or []
        missing = [cap for cap in ("deliver", "readback", "stop") if cap not in caps]
        if missing:
            gaps.append(f"{self.role} 桥接缺少能力：{'、'.join(missing)}")
        if not self._token():
            gaps.append(f"{self.role} 缺少桥接令牌（token_file 必须在 config 目录内）")
        base = str(manifest.get("base_url") or "").strip()
        if base and not self._loopback(base):
            gaps.append(f"{self.role} 桥接地址不是允许的回环端点")
        if self.require_tls:
            try:
                self._tls_config(manifest)
            except (OSError, ValueError):
                gaps.append(f"{self.role} 共享试点缺少受保护的固定 TLS 证书")
        return gaps

    def _token(self) -> str:
        manifest = self._manifest()
        token_file = str(manifest.get("token_file") or "")
        if token_file:
            candidate = Path(token_file)
            if not candidate.is_absolute():
                candidate = self.config_dir / candidate
            try:
                resolved = candidate.resolve()
                base = self.config_dir.resolve()
                if not resolved.is_relative_to(base):
                    return ""  # 真实路径必须在受控 config 目录内（防同名兄弟目录）
                return resolved.read_text(encoding="utf-8").strip()
            except (OSError, ValueError):
                return ""
        return os.environ.get(f"TRISESSION_{self.role.upper()}_BRIDGE_TOKEN", "").strip()

    @staticmethod
    def _loopback(base_url: str) -> bool:
        try:
            parsed = urlparse(base_url)
            host = parsed.hostname or ""
            if parsed.scheme not in ("http", "https"):
                return False
            if parsed.username or parsed.password:
                return False
        except ValueError:
            return False
        return host in ("127.0.0.1", "localhost", "::1")

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None,
                 require_switch: bool = True) -> dict[str, Any]:
        if require_switch and os.environ.get(REAL_DELIVERY_ENV) != "1":
            return {"error": "real_delivery_disabled"}
        if not require_switch and not (method == "GET" and (path == "/health"
                                                             or (self.require_tls and path.startswith("/rebind/target?id="))
                                                             or path.startswith("/receipt/"))):
            return {"error": "real_delivery_disabled"}
        manifest = self._manifest()
        base = str(manifest.get("base_url") or "").rstrip("/")
        if not base:
            return {"error": "no_base_url"}
        if not self._loopback(base):
            return {"error": "bridge_not_loopback", "detail": "桥接地址必须是回环地址"}
        if self.require_tls:
            try:
                host, port, cert, pin = self._tls_config(manifest)
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.minimum_version = ssl.TLSVersion.TLSv1_3
                context.check_hostname = False
                context.verify_mode = ssl.CERT_REQUIRED
                context.load_verify_locations(cafile=str(cert))
            except (OSError, ValueError, ssl.SSLError):
                return {"error": "bridge_tls_config_invalid"}
            token = self._token()
            if not token:
                return {"error": "missing_token"}
            class PinnedConnection(http.client.HTTPSConnection):
                def connect(self):
                    super().connect()
                    peer = self.sock.getpeercert(binary_form=True) if self.sock else None
                    if not peer or not hmac.compare_digest(hashlib.sha256(peer).hexdigest(), pin):
                        self.close()
                        raise ssl.SSLError("bridge_tls_pin_mismatch")
            conn = PinnedConnection(host, port, timeout=BRIDGE_TIMEOUT, context=context)
            try:
                conn.connect()
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
                conn.request(method, path, body=data, headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
                response = conn.getresponse()
                raw = response.read()
                if response.status >= 400:
                    return {"error": f"http_{response.status}", "detail": raw.decode("utf-8", "replace")[:300]}
                return json.loads(raw.decode("utf-8"))
            except (ssl.SSLError, OSError, http.client.HTTPException, ValueError) as exc:
                return {"error": "bridge_tls_unverified", "detail": str(exc)[:300]}
            finally:
                conn.close()
        token = self._token()
        if not token:
            return {"error": "missing_token"}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
                return None

        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(request, timeout=BRIDGE_TIMEOUT) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return {"error": f"http_{exc.code}", "detail": exc.read().decode("utf-8", "replace")[:300]}
        except urllib.error.URLError as exc:
            reason = str(getattr(exc, "reason", exc))
            if "refused" in reason.lower() or "actively refused" in reason.lower():
                return {"error": "bridge_unreachable", "detail": reason}
            return {"error": "bridge_unknown", "detail": reason}
        except (TimeoutError, OSError) as exc:
            return {"error": "bridge_unknown", "detail": str(exc)}
        except ValueError as exc:
            return {"error": "bridge_bad_response", "detail": str(exc)}

    def probe(self, binding: dict[str, Any]) -> list[str]:
        gaps: list[str] = []
        if not binding:
            return [f"{self.role} 未登记绑定"]
        if str(binding.get("verified")) not in ("1", "True", "true"):
            gaps.append(f"{self.role} 绑定未核验")
        manifest = self._manifest()
        manifest_gaps = self._manifest_gaps()
        gaps.extend(manifest_gaps)
        if not manifest_gaps:
            for field in ("host", "session_id", "account", "workspace"):
                expected = str(binding.get(field) or "")
                actual = str(manifest.get(field) or "")
                if (expected and actual and expected != actual
                        and not (field == "session_id" and self._rebound_dsh(binding, manifest))):
                    gaps.append(f"{self.role} 桥接清单 {field} 与绑定不一致")
            health = self._request("GET", "/health", require_switch=False)
            if not isinstance(health, dict):
                gaps.append(f"{self.role} /health 返回非对象 JSON，按 bridge_bad_response 处理")
            elif health.get("error"):
                gaps.append(f"{self.role} 桥接不可用：{health.get('error')}")
            else:
                for field in ("host", "session_id", "account", "workspace"):
                    expected = str(binding.get(field) or "")
                    actual = str(health.get(field) or "")
                    if not actual:
                        gaps.append(f"{self.role} /health 缺少 {field}")
                    elif not expected or expected != actual:
                        gaps.append(f"{self.role} 桥接回报 {field} 与绑定不一致")
        return gaps

    def _rebound_dsh(self, binding: dict[str, Any], manifest: dict[str, Any]) -> bool:
        generation = binding.get("generation")
        return (self.role == "dsh" and self.require_tls is True and manifest.get("session_rebind") is True
                and isinstance(generation, str) and re.fullmatch(r"[1-9][0-9]{0,15}", generation) is not None
                and generation != "1")

    def probe_live_health(self, binding: dict[str, Any]) -> list[str]:
        """Read one DSH target through pinned TLS without assuming prior verification."""
        if self.role != 'dsh' or self.require_tls is not True or not isinstance(binding, dict):
            return ['DSH 固定 TLS 或目标绑定不可用']
        gaps = self._manifest_gaps()
        if gaps:
            return gaps
        manifest = self._manifest()
        fields = ('host', 'account', 'workspace', 'session_id', 'host_version')
        if any(not binding.get(k) or (manifest.get(k) != binding[k]
               and not (k == "session_id" and self._rebound_dsh(binding, manifest))) for k in fields):
            return ['DSH 桥配置与固定目标不一致']
        health = self._request('GET', '/health', require_switch=False)
        if (not isinstance(health, dict) or health.get('error')
                or any(health.get(k) != binding[k] for k in fields)):
            return ['DSH 实时健康回读与固定目标不一致']
        native = health.get('target_state_readback')
        if (not isinstance(native, dict) or native.get('confirmed') is not True
                or type(native.get('running')) is not bool or native.get('session_id') != binding['session_id']):
            return ['DSH 原生目标状态未确认']
        return []

    def probe_rebind_candidate(self, binding: dict[str, Any], target_id: str) -> bool:
        if (self.role != "dsh" or self.require_tls is not True or self._manifest_gaps()
                or not isinstance(target_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", target_id)
                or target_id == binding.get("session_id")):
            return False
        manifest = self._manifest()
        fields = ("host", "account", "workspace", "host_version")
        if (manifest.get("session_rebind") is not True
                or any(not binding.get(k) or manifest.get(k) != binding[k] for k in fields)):
            return False
        response = self._request("GET", "/rebind/target?id=" + urllib.parse.quote(target_id, safe=""),
                                 require_switch=False)
        if (not isinstance(response, dict) or response.get("error")
                or any(response.get(k) != binding[k] for k in fields)):
            return False
        native = response.get("target_state_readback")
        return (isinstance(native, dict) and native.get("confirmed") is True
                and native.get("running") is False and native.get("session_id") == target_id)

    def worktree_idle(self, binding: dict[str, Any]) -> bool:
        if self._manifest_gaps():
            return False
        health = self._request("GET", "/health", require_switch=False)
        if not isinstance(health, dict) or health.get("error"):
            return False
        if any(not binding.get(k) or health.get(k) != binding[k]
               for k in ("host", "account", "workspace", "session_id", "host_version")):
            return False
        native = health.get("target_state_readback")
        return (isinstance(native, dict) and native.get("confirmed") is True
                and native.get("running") is False
                and (not self.require_tls or native.get("session_id") == binding.get("session_id")))

    @staticmethod
    def _normalize_opencode_dispatch(envelope: dict[str, Any],
                                      result: dict[str, Any]) -> dict[str, Any]:
        delivery_id = envelope.get("delivery_id")
        session_id = envelope.get("session_id")
        pending = {"state": "unknown", "delivery_id": delivery_id,
                   "detail": "OpenCode native message ownership is unverified"}
        if result.get("state") not in ("submitted", "delivered"):
            return pending
        receipt = result.get("receipt")
        native = result.get("native")
        if not isinstance(receipt, dict) or not isinstance(native, dict):
            return pending
        fields = ("delivery_id", "dispatch_id", "task_id", "attempt_no",
                  "host", "session_id", "account", "workspace")
        if (not all(envelope.get(key) and receipt.get(key) == envelope[key] for key in fields)
                or result.get("delivery_id") != delivery_id or receipt.get("persisted") is not True
                or type(receipt.get("attempt_no")) is not int
                or _parse_time(receipt.get("observed_at")) is None):
            return pending
        enqueue = native.get("enqueue")
        delivered = native.get("delivered")
        projection = native.get("projection")
        coverage = native.get("coverage")
        if not all(isinstance(item, dict) for item in (enqueue, delivered, projection, coverage)):
            return pending
        inbox_id = enqueue.get("inbox_id")
        enqueue_seq = enqueue.get("seq")
        delivered_seq = delivered.get("seq")
        if (not isinstance(inbox_id, str) or not inbox_id.strip()
                or enqueue.get("type") != "session.inbox.enqueued"
                or delivered.get("type") != "session.inbox.delivered"
                or enqueue.get("delivery_id") != delivery_id
                or enqueue.get("session_id") != session_id or delivered.get("session_id") != session_id
                or enqueue.get("aggregate_id") != session_id or delivered.get("aggregate_id") != session_id
                or delivered.get("inbox_id") != inbox_id
                or type(enqueue_seq) is not int or type(delivered_seq) is not int
                or type(coverage.get("baseline_seq")) is not int
                or type(coverage.get("observed_seq")) is not int
                or not 0 <= coverage["baseline_seq"] < enqueue_seq < delivered_seq <= coverage["observed_seq"]
                or coverage.get("continuous") is not True
                or type(coverage.get("matching_inbox_ids")) is not int
                or coverage["matching_inbox_ids"] != 1):
            return pending
        command_hash = receipt.get("command_sha256")
        if (not isinstance(command_hash, str) or len(command_hash) != 64
                or any(char not in "0123456789abcdef" for char in command_hash)
                or projection.get("body_sha256") != command_hash
                or projection.get("type") != "user" or projection.get("message_id") != inbox_id
                or projection.get("session_id") != session_id
                or projection.get("delivery_id") != delivery_id
                or receipt.get("native_message_id") != inbox_id):
            return pending
        return {**result, "state": "delivered"}

    def _normalize_delivery(self, envelope: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        if (envelope.get("harness", self.role) == "opencode"
                and envelope.get("kind") == "dispatch"):
            return self._normalize_opencode_dispatch(envelope, result)
        if envelope.get("harness", self.role) != "dsh" or envelope.get("kind") != "dispatch":
            return result
        real = envelope.get("source") == "real"
        state = result.get("state")
        if state != "submitted" and (state != "delivered" or not real):
            return result
        receipt = result.get("receipt")
        native = result.get("native")
        delivery_id = str(envelope.get("delivery_id") or "")
        message_id = result.get("native_message_id")
        if (state == "submitted" and isinstance(receipt, dict) and isinstance(native, dict)
                and delivery_id
                and result.get("persisted") is True and receipt.get("persisted") is True
                and receipt.get("delivery_id") == delivery_id
                and result.get("delivery_id", delivery_id) == delivery_id
                and result.get("native_rpc_id") == native.get("rpc_id") == delivery_id
                and isinstance(message_id, str) and message_id.strip()
                and native.get("message_id") == receipt.get("native_message_id") == message_id
                and native.get("event_type") == "user/message"
                and native.get("surface_op") in (None, "append")
                and native.get("source") in ("session/events", "session/page")
                and type(native.get("event_seq")) is int
                and type(receipt.get("native_baseline_seq")) is int
                and native["event_seq"] > receipt["native_baseline_seq"]
                and (not envelope.get("execution_workspace") or
                     receipt.get("execution_workspace") == envelope["execution_workspace"])
                and (not real or all(envelope.get(key) and receipt.get(key) == envelope[key]
                                     for key in ("account", "workspace")))
                and all(str(receipt.get(key) or "") == str(envelope.get(key) or "")
                        for key in ("host", "session_id", "task_id", "attempt_no", "dispatch_id"))):
            return {**result, "state": "delivered", "delivery_id": delivery_id}
        return {"state": "unknown", "delivery_id": delivery_id,
                "detail": "DSH 原生回执归属或事件序列待核"}

    def deliver(self, envelope: dict[str, Any]) -> dict[str, Any]:
        gaps = self._manifest_gaps()
        if gaps:
            return {"state": "blocked", "detail": "；".join(gaps)}
        if os.environ.get(REAL_DELIVERY_ENV) != "1":
            return {"state": "blocked",
                    "detail": f"证据已齐但未开启真实投递开关（{REAL_DELIVERY_ENV}=1）"}
        result = self._request("POST", "/deliver", envelope)
        if result.get("error") == "bridge_unreachable":
            return {"state": "blocked", "detail": f"桥接不可达：{result.get('detail')}"}
        if result.get("error"):
            return {"state": "unknown", "detail": f"桥接结果未知：{result.get('error')}"}
        return self._normalize_delivery(envelope, result)

    def poll(self, envelope: dict[str, Any]) -> dict[str, Any]:
        return self.verify(envelope)

    def verify(self, envelope: dict[str, Any]) -> dict[str, Any]:
        delivery_id = str(envelope.get("delivery_id") or envelope.get("dispatch_id") or "")
        result = self._request("GET", f"/receipt/{delivery_id}", require_switch=False)
        if result.get("error"):
            return {"state": "unknown", "detail": f"读回失败：{result.get('error')}"}
        return self._normalize_delivery(envelope, result)

    def stop(self, envelope: dict[str, Any]) -> dict[str, Any]:
        result = self._request("POST", "/stop", {"task_id": envelope.get("task_id"),
                                                 "attempt_no": envelope.get("attempt_no")})
        if result.get("error"):
            return {"state": "unconfirmed", "detail": f"停写确认失败：{result.get('error')}"}
        return result


class AntigravityWakeAdapter(Adapter):
    """将 antigravity_wakes 模块接入协调器的原生定向唤醒适配器。"""

    def __init__(self, role: str, root: Path, config_dir: Path):
        self.role = role
        self.root = Path(root)
        self.config_dir = Path(config_dir)

    def _bridge_cfg(self) -> dict[str, Any]:
        path = self.config_dir / f"{self.role}.bridge.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _wake_db(self) -> Path:
        return self.root / "antigravity_wakes.sqlite3"

    def probe(self, binding: dict[str, Any]) -> list[str]:
        gaps: list[str] = []
        if os.environ.get(REAL_DELIVERY_ENV) != "1":
            gaps.append(f"未开启真实投递开关 {REAL_DELIVERY_ENV}=1")
        if not str(binding.get("session_id") or "").strip():
            gaps.append("Antigravity 绑定缺少 session_id（conversation_id）")
        cfg = self._bridge_cfg()
        agentapi = cfg.get("agentapi_bat")
        if agentapi and not Path(str(agentapi)).is_file():
            gaps.append(f"agentapi.bat 不存在：{agentapi}")
        return gaps

    def _build_receipt(self, envelope: dict[str, Any], delivery_id: str,
                       conv_id: str, record: dict[str, Any]) -> dict[str, Any]:
        return {
            "receipt_id": f"AGWAKE-{delivery_id}",
            "delivery_id": delivery_id,
            "host": str(envelope.get("host") or "antigravity-desktop"),
            "session_id": conv_id,
            "observed_at": _now(),
            "evidence": {
                "mode": "antigravity-wake",
                "state": record.get("state"),
                "target_sha": record.get("target_sha"),
                "content_sha": record.get("content_sha"),
                "stdout_sha": record.get("stdout_sha"),
                "send_count": record.get("send_count"),
            },
        }

    def deliver(self, envelope: dict[str, Any]) -> dict[str, Any]:
        if os.environ.get(REAL_DELIVERY_ENV) != "1":
            return {"state": "blocked", "detail": f"未开启 {REAL_DELIVERY_ENV}=1，禁止真实唤醒"}
        from . import antigravity_wakes as agw

        cfg = self._bridge_cfg()
        conv_id = str(envelope.get("session_id") or cfg.get("session_id") or "").strip()
        delivery_id = str(envelope.get("delivery_id") or envelope.get("dispatch_id") or "").strip()
        if not conv_id or not delivery_id:
            return {"state": "blocked", "detail": "缺少目标会话 ID 或 delivery_id"}
        body = str(envelope.get("body") or "").strip()
        if not body:
            body = (
                f"[Team up] dispatch={envelope.get('dispatch_id') or delivery_id} "
                f"task={envelope.get('task_id') or ''} title={envelope.get('task_title') or ''}"
            ).strip()
        try:
            timeout_val = float(cfg.get("timeout") or BRIDGE_TIMEOUT)
            if timeout_val <= 0:
                timeout_val = BRIDGE_TIMEOUT
        except (TypeError, ValueError):
            timeout_val = BRIDGE_TIMEOUT
        agentapi_bat = Path(cfg["agentapi_bat"]) if cfg.get("agentapi_bat") else None
        sender_fn = lambda tid, ttl, cnt: agw.default_sender(
            tid, ttl, cnt, agentapi_path=agentapi_bat, timeout=timeout_val
        )
        try:
            res = agw.dispatch_wake(
                self._wake_db(),
                delivery_id,
                conv_id,
                body,
                title=f"Team up {envelope.get('task_id') or delivery_id}",
                sender=sender_fn,
            )
        except Exception as exc:
            return {"state": "unknown", "delivery_id": delivery_id, "detail": f"antigravity_wake_exception:{type(exc).__name__}"}
        status = str(res.get("status") or "")
        record = res.get("record") or {}
        if status in ("sent", "replayed_original_receipt") and record.get("state") == "sent":
            return {
                "state": "delivered",
                "delivery_id": delivery_id,
                "detail": status,
                "receipt": self._build_receipt(envelope, delivery_id, conv_id, record),
            }
        # 仅当进程从未启动（precheck_failed 且 send_count == 0）才可确证未送达；
        # 进程已执行后非零退出（send_failed）、超时、reserved 或 conflict 均可能已送达宿主，必须保持 unknown 禁止重派！
        if status in ("precheck_failed", "replayed_precheck_failed") and int(record.get("send_count") or 0) == 0:
            return {
                "state": "failed",
                "delivery_id": delivery_id,
                "detail": status,
            }
        return {
            "state": "unknown",
            "delivery_id": delivery_id,
            "detail": status or "antigravity_wake_uncertain",
        }

    def verify(self, envelope: dict[str, Any]) -> dict[str, Any]:
        import sqlite3
        from .antigravity_wakes import _sha256, recover

        delivery_id = str(envelope.get("delivery_id") or envelope.get("dispatch_id") or "").strip()
        conv_id = str(envelope.get("session_id") or "").strip()
        if not delivery_id or not conv_id:
            return {"state": "unknown", "delivery_id": delivery_id, "detail": "wake_missing_target_or_delivery"}
        try:
            res = recover(self._wake_db(), delivery_id)
        except sqlite3.Error:
            return {"state": "unknown", "delivery_id": delivery_id, "detail": "wake_db_unreadable"}
        rstatus = str(res.get("status") or "")
        if rstatus in ("schema_missing", "db_unreadable"):
            return {"state": "unknown", "delivery_id": delivery_id, "detail": f"wake_{rstatus}"}
        record = res.get("record")
        if rstatus != "recovered" or not isinstance(record, dict):
            return {"state": "unknown", "delivery_id": delivery_id, "detail": "wake_record_not_found"}
        if record.get("target_sha") != _sha256(conv_id):
            return {"state": "unknown", "delivery_id": delivery_id, "detail": "wake_target_mismatch"}
        st = str(record.get("state") or "")
        if st == "sent":
            return {
                "state": "delivered",
                "delivery_id": delivery_id,
                "receipt": self._build_receipt(envelope, delivery_id, conv_id, record),
            }
        if st == "precheck_failed" and int(record.get("send_count") or 0) == 0:
            return {"state": "not_delivered", "delivery_id": delivery_id, "detail": "wake_precheck_failed"}
        # send_failed（进程已启动非零退出）和 reserved 均属结果不明，绝不可判 not_delivered！
        return {"state": "unknown", "delivery_id": delivery_id, "detail": f"wake_state_{st or 'unknown'}"}

    def stop(self, envelope: dict[str, Any]) -> dict[str, Any]:
        return {"state": "unconfirmed", "detail": "Antigravity 原生停写无宿主证据，保持 BLOCKED"}


class Registry:
    """按 Harness 配置选择适配器；适配器以会话绑定（session key）区分宿主。"""

    def __init__(self, root: Path, config_dir: Path, mode: str = "synthetic"):
        self.root = Path(root)
        self.config_dir = Path(config_dir)
        self.mode = mode
        self.require_dsh_tls = False
        self._cache: dict[tuple[str, str], Adapter] = {}
        self.harnesses = load_harnesses(self.config_dir)

    def harness(self, name: str) -> dict[str, Any]:
        return self.harnesses.get(name) or {"transport": "bridge"}

    def transport(self, harness: str) -> str:
        transport = str(self.harness(harness).get("transport") or "bridge")
        if self.mode == "synthetic" and transport != "self":
            return "synthetic"
        return transport

    def _get(self, harness: str, session_key: str) -> Adapter:
        key = (harness, session_key)
        shared_dsh = self.require_dsh_tls and (str(harness).casefold() == "dsh" or str(session_key).casefold() == "dsh")
        if shared_dsh and (harness != "dsh" or session_key != "dsh" or self.mode != "native"
                           or self.transport(harness) != "bridge"):
            raise ValueError("shared DSH requires its exact authenticated native bridge identity")
        if key not in self._cache:
            transport = self.transport(harness)
            if transport == "self":
                self._cache[key] = SelfAdapter(session_key)
            elif transport == "synthetic":
                self._cache[key] = SyntheticAdapter(session_key, self.root)
            elif transport == "antigravity-wake":
                self._cache[key] = AntigravityWakeAdapter(session_key, self.root, self.config_dir)
            else:
                self._cache[key] = HostBridgeAdapter(session_key, self.config_dir,
                                                     require_tls=self.require_dsh_tls and harness == "dsh")
        adapter = self._cache[key]
        if shared_dsh:
            if not isinstance(adapter, HostBridgeAdapter):
                raise ValueError("shared DSH adapter cache is not an authenticated bridge")
            adapter.require_tls = True
        return adapter

    def probe(self, harness: str, session_key: str, binding: dict[str, Any]) -> list[str]:
        adapter = self._get(harness, session_key)
        return adapter.probe(binding)

    def worktree_idle(self, harness: str, session_key: str, binding: dict[str, Any]) -> bool:
        adapter = self._get(harness, session_key)
        if isinstance(adapter, SyntheticAdapter):
            return not adapter.probe(binding) and adapter._load().get("status") == "idle"
        return isinstance(adapter, HostBridgeAdapter) and adapter.worktree_idle(binding)

    def deliver(self, harness: str, session_key: str, envelope: dict[str, Any]) -> dict[str, Any]:
        return self._get(harness, session_key).deliver(envelope)

    def poll(self, harness: str, session_key: str, envelope: dict[str, Any]) -> dict[str, Any]:
        return self._get(harness, session_key).poll(envelope)

    def verify(self, harness: str, session_key: str, envelope: dict[str, Any]) -> dict[str, Any]:
        return self._get(harness, session_key).verify(envelope)

    def stop(self, harness: str, session_key: str, envelope: dict[str, Any]) -> dict[str, Any]:
        return self._get(harness, session_key).stop(envelope)

    def synthetic(self, session_key: str) -> SyntheticAdapter:
        for (harness, key), adapter in self._cache.items():
            if key == session_key and isinstance(adapter, SyntheticAdapter):
                return adapter
        adapter = SyntheticAdapter(session_key, self.root)
        self._cache[("synthetic", session_key)] = adapter
        return adapter


def load_harnesses(config_dir: Path) -> dict[str, dict[str, Any]]:
    """Harness 配置：决定某 Harness 走 self / synthetic / bridge 适配器。"""
    defaults = {
        "codex": {"transport": "self"},
        "antigravity": {"transport": "antigravity-wake"},
        "dsh": {"transport": "bridge"},
        "kimi": {"transport": "bridge"},
        "synthetic-extra": {"transport": "synthetic"},
    }
    path = Path(config_dir) / "harnesses.json"
    if not path.exists():
        return defaults
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return defaults
    merged = dict(defaults)
    for name, value in (data or {}).items():
        if isinstance(value, dict):
            merged[str(name)] = value
    return merged


def build_registry(root: Path, config_dir: Path | None = None,
                   mode: str | None = None) -> Registry:
    """mode=synthetic（默认）时非 self 的 Harness 统一走合成适配器；native 走桥接。"""
    root = Path(root)
    config_dir = Path(config_dir) if config_dir else root.parent / "config"
    chosen = (mode or os.environ.get("TRISESSION_ADAPTER_MODE") or "synthetic").strip().lower()
    return Registry(root, config_dir, mode=chosen)


