#!/usr/bin/env python
"""Kimi Desktop 本机 HostBridge 适配进程（DSH 侧）。

把 Kimi Code Desktop 内嵌 server 的已授权本机 API 适配为 trisession HostBridge v1：
  GET  /health
  GET  /binding            纯只读绑定核对，永不写绑定文件
  POST /binding/recheck    显式授权（Bearer + config authorization + 请求体 authorization）
  POST /deliver
  GET  /receipt/<delivery_id>
  POST /stop

安全边界（R10 返修）：
- 绑定模式缺省 strict（``config.binding_mode`` 省略时为 strict，绝不再是 off）。
- strict 不只核对端口/PID/进程名/配置，还把「已验证宿主」与「实际携带宿主凭据
  的连接」绑定：每次带凭据的请求在同一条已建立的 TCP 连接上先证明服务端接收方
  （Windows: netstat TCP 表里该连接的 owning PID）等于当前核对到的监听 PID，证明
  失败则不发送请求字节。当前通道无法证明接收方时，在任何宿主凭据请求之前返回
  blocked/BLOCKED（capability=BLOCKED），不发 session/prompt/abort/message/prompts。
- 合成适配器与真实客户端不能仅靠 ``binding_mode`` 开关混用：``binding_mode=off``
  （任何非 strict）只允许显式合成 transport（``config.synthetic_transport: true``
  且环境 ``TRISESSION_ALLOW_SYNTHETIC_TRANSPORT=1``），否则启动拒绝或在任何凭据
  调用前 403。真实缺省一律 strict。
- 绑定结果/证据包含：调用顺序、接收方标识摘要、绑定文件写入前后字节摘要。
- 投递先可靠登记（跨进程文件锁 + 临时文件 + fsync + replace）再调用宿主；账本
  首次缺失与已有账本损坏/不可读严格区分，后者 ``state_registry_unreadable`` /
  ``not_sent``，绝不以空账本继续。送达只认宿主原生 prompt_id + 同一原会话 message
  的 prompt_ids 唯一归属，禁止把本地 delivery_id 冒充 native prompt_id。
- 停写确认每一轮独立评估主轮/队列/完整预期子任务/逐项终态/整数 pendingWrites=0，
  且读回发起时间晚于最后子任务停写时间；不跨轮保留任何 ok 标记。

开发/自测默认拒绝真实投递；仅当进程环境 TRISESSION_ALLOW_REAL_DELIVERY=1 时才
允许 strict 真实路径的 POST /deliver 与 /stop。显式合成 transport 下走合成路径。
本进程只绑定回环地址，使用令牌文件认证；令牌不写入日志。

用法：
  python bridges/kimi_host_bridge.py --config config/kimi.hostbridge.json
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import http.client
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote, unquote, urlparse

LOOPBACK = ("127.0.0.1", "localhost", "::1")
CLIENT_HEADERS = {
    "X-Kimi-Client-Id": "dsh-host-bridge",
    "X-Kimi-Client-Name": "DSH HostBridge",
    "X-Kimi-Client-Version": "0.1.0",
    "X-Kimi-Client-Ui-Mode": "desktop",
}
REAL_DELIVERY_ENV = "TRISESSION_ALLOW_REAL_DELIVERY"
SYNTHETIC_TRANSPORT_ENV = "TRISESSION_ALLOW_SYNTHETIC_TRANSPORT"
DEFAULT_SETTLE_TIMEOUT = 25.0
STOP_TERMINAL_CHILD_STATES = frozenset({
    "stopped", "completed", "failed", "cancelled", "exited", "done",
    "terminated", "finished", "aborted",
})
STOP_MAX_ROUNDS = 20
STOP_POLL_INTERVAL = 0.5
STATE_FILENAME_SUFFIX = ".lock"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_of(value: Any) -> str:
    return "sha256:" + sha256_hex(canonical(value).encode("utf-8"))


def parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def snapshot_file(path: Path) -> dict[str, Any]:
    """绑定文件字节摘要快照（只读；不存在时 exists=False）。"""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {"exists": False, "bytes": 0, "sha256": None}
    except OSError:
        return {"exists": True, "bytes": None, "sha256": None, "error": "unreadable"}
    return {"exists": True, "bytes": len(raw), "sha256": sha256_hex(raw)}


def read_token(path: str) -> str:
    return Path(path).read_text(encoding="utf-8").strip()


# ---------------------------------------------------------------------------
# 绑定模式 / 合成 transport 门控（main 与测试共用的纯策略）
# ---------------------------------------------------------------------------

class ConfigError(RuntimeError):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def resolve_binding_mode(config: dict[str, Any]) -> str:
    """绑定模式：缺省 strict；只支持 strict / off（off 仅显式合成 transport）。"""
    raw = config.get("binding_mode")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "strict"
    mode = str(raw).strip().lower()
    if mode not in ("strict", "off"):
        raise ConfigError("unsupported_binding_mode", mode)
    return mode


def synthetic_transport_requested(config: dict[str, Any]) -> bool:
    return config.get("synthetic_transport") is True


def synthetic_transport_authorized(config: dict[str, Any],
                                   environ: dict[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return (synthetic_transport_requested(config)
            and env.get(SYNTHETIC_TRANSPORT_ENV) == "1")


def validate_runtime_config(config: dict[str, Any],
                            environ: dict[str, str] | None = None) -> dict[str, Any]:
    """启动前策略校验；返回 {"mode", "synthetic_transport"}，不合法抛 ConfigError。

    - 缺省 binding_mode -> strict（真实缺省一律 strict）。
    - 显式声明 synthetic_transport 但未开环境开关 -> 拒绝（不得只靠 binding_mode 混用）。
    - 非 strict 但未显式合成 transport -> 拒绝。
    """
    mode = resolve_binding_mode(config)
    requested = synthetic_transport_requested(config)
    authorized = synthetic_transport_authorized(config, environ)
    if requested and not authorized:
        raise ConfigError("synthetic_transport_not_authorized",
                          f"{SYNTHETIC_TRANSPORT_ENV}=1 才允许显式合成 transport")
    if mode == "strict" and requested:
        raise ConfigError("strict_requires_real_receiver_proof",
                          "strict 不得用合成 transport；不得因配置开关把真实客户端降级为合成")
    if mode != "strict" and not authorized:
        raise ConfigError("non_strict_binding_requires_synthetic_transport",
                          "binding_mode=off 只能用于显式合成 transport")
    return {"mode": mode, "synthetic_transport": authorized}


# ---------------------------------------------------------------------------
# 可证明接收方的 transport（真实 Windows TCP 表 / 显式合成）
# ---------------------------------------------------------------------------

class ReceiverUnverified(RuntimeError):
    """携带宿主凭据的连接未能证明接收方；调用方必须按 BLOCKED 处理。"""

    def __init__(self, proof: dict[str, Any]) -> None:
        super().__init__(str(proof.get("reason") or "receiver_unverified"))
        self.proof = proof


class ReceiverProver:
    """证明「即将写入凭据字节的连接」的服务端接收方身份。"""

    kind = "unavailable"

    def capability(self) -> dict[str, Any]:
        return {"ok": False, "reason": "receiver_proof_unavailable",
                "method": "none"}

    def authorized(self) -> bool:
        return False

    def authorization_error(self) -> str:
        return "receiver_proof_unavailable"

    def prove(self, sock: Any, expected: dict[str, Any]) -> dict[str, Any]:
        return {"ok": False, "kind": self.kind, "reason": "receiver_proof_unavailable",
                "expected": dict(expected or {})}


def _windows_netstat_rows() -> tuple[list[str] | None, str]:
    executable = shutil.which("netstat")
    if not executable:
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        candidate = Path(system_root) / "System32" / "netstat.exe"
        executable = str(candidate) if candidate.exists() else ""
    if not executable:
        return None, "netstat_unavailable"
    try:
        # netstat uses the console code page even when the Python runner is UTF-8.
        # The receiver proof consumes only ASCII protocol, address and PID fields.
        completed = subprocess.run([executable, "-ano", "-p", "TCP"],
                                   capture_output=True, encoding="ascii", errors="replace", timeout=8)
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"netstat_failed:{type(error).__name__}"
    if completed.returncode != 0:
        return None, f"netstat_exit_{completed.returncode}"
    return (completed.stdout or "").splitlines(), ""


def parse_netstat_receiver_pid(lines: list[str], local_port: int,
                               client_port: int) -> tuple[int, int]:
    """从 netstat 行里找「服务端连接」行：本地端口=目标端口、对端端口=客户端端口。

    返回 (pid, candidate_rows)；找不到时 pid=0。不依赖本地化状态列。
    """
    suffix_local = f":{local_port}"
    suffix_remote = f":{client_port}"
    found: list[int] = []
    for line in lines:
        tokens = line.split()
        if len(tokens) < 4 or tokens[0] != "TCP":
            continue
        local, foreign = tokens[1], tokens[2]
        if not local.endswith(suffix_local) or not foreign.endswith(suffix_remote):
            continue
        try:
            pid = int(tokens[-1])
        except ValueError:
            continue
        if pid > 0:
            found.append(pid)
    return (found[0] if found else 0), len(found)


class WindowsTcpReceiverProver(ReceiverProver):
    """真实能力：用本机 TCP 表证明连接接收方 PID，不读凭据、不接触宿主 token。"""

    kind = "windows_tcp_table"

    def capability(self) -> dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "reason": "platform_not_windows",
                    "method": "windows-tcp-table"}
        rows, error = _windows_netstat_rows()
        if rows is None:
            return {"ok": False, "reason": error, "method": "windows-tcp-table"}
        return {"ok": True, "reason": "", "method": "windows-tcp-table",
                "rows": len(rows)}

    def authorized(self) -> bool:
        return True

    def authorization_error(self) -> str:
        return ""

    def prove(self, sock: Any, expected: dict[str, Any]) -> dict[str, Any]:
        try:
            client_port = int(sock.getsockname()[1])
            peer_port = int(sock.getpeername()[1])
        except OSError as error:
            return {"ok": False, "kind": self.kind,
                    "reason": f"socket_unavailable:{type(error).__name__}"}
        expected_pid = 0
        try:
            expected_pid = int(expected.get("pid") or 0)
        except (TypeError, ValueError):
            expected_pid = 0
        expected_port = 0
        try:
            expected_port = int(expected.get("port") or 0)
        except (TypeError, ValueError):
            expected_port = 0
        proof: dict[str, Any] = {"ok": False, "kind": self.kind,
                                 "method": "windows-tcp-table",
                                 "localPort": client_port, "targetPort": peer_port,
                                 "expectedPid": expected_pid, "pid": 0,
                                 "observedAt": now_iso()}
        if expected_pid <= 0 or expected_port <= 0:
            proof["reason"] = "expected_receiver_missing"
            return proof
        if peer_port != expected_port:
            proof["reason"] = "connection_port_mismatch"
            return proof
        rows, error = _windows_netstat_rows()
        if rows is None:
            proof["reason"] = error or "netstat_unavailable"
            return proof
        pid, candidates = parse_netstat_receiver_pid(rows, expected_port, client_port)
        proof.update({"pid": pid, "candidateRows": candidates})
        if pid <= 0:
            proof["reason"] = "connection_receiver_not_found"
            return proof
        if pid != expected_pid:
            proof["reason"] = "connection_receiver_pid_mismatch"
            return proof
        proof["ok"] = True
        return proof


class SyntheticTransportProver(ReceiverProver):
    """显式合成 transport（测试/隔离）；只有 config + 环境开关同时有效才可信。"""

    kind = "synthetic"

    def __init__(self, policy: Any = None) -> None:
        self._policy = policy

    def authorized(self) -> bool:
        if self._policy is None:
            return False
        try:
            return bool(self._policy())
        except Exception:  # pragma: no cover - 策略异常按未授权处理
            return False

    def authorization_error(self) -> str:
        return "" if self.authorized() else "synthetic_transport_not_authorized"

    def capability(self) -> dict[str, Any]:
        if not self.authorized():
            return {"ok": False, "reason": "synthetic_transport_not_authorized",
                    "method": "declared-synthetic"}
        return {"ok": True, "reason": "", "method": "declared-synthetic"}

    def prove(self, sock: Any, expected: dict[str, Any]) -> dict[str, Any]:
        if not self.authorized():
            return {"ok": False, "kind": self.kind,
                    "reason": "synthetic_transport_not_authorized"}
        return {"ok": True, "kind": self.kind, "method": "declared-synthetic",
                "receiver": dict(expected or {}), "observedAt": now_iso()}


# ---------------------------------------------------------------------------
# 宿主客户端：每条凭据连接先证明接收方，再写请求字节
# ---------------------------------------------------------------------------

class KimiClient:
    def __init__(self, base_url: str, token: str, session_id: str,
                 prover: ReceiverProver | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        parsed = urlparse(self.base_url)
        self.host = str(parsed.hostname or "")
        try:
            self.port = int(parsed.port or 0)
        except (TypeError, ValueError):
            self.port = 0
        self.token = token
        self.session_id = session_id
        self.prover: ReceiverProver = prover if prover is not None else ReceiverProver()
        self._ctx = threading.local()

    # ---- 凭据调用作用域（线程隔离） ---------------------------------
    def begin_credential_call(self, expected: dict[str, Any]) -> None:
        self._ctx.expected = dict(expected or {})
        self._ctx.last_proof = None

    def end_credential_call(self) -> None:
        self._ctx.expected = None

    @property
    def last_proof(self) -> dict[str, Any] | None:
        proof = getattr(self._ctx, "last_proof", None)
        return dict(proof) if isinstance(proof, dict) else None

    # ---- HTTP ---------------------------------------------------------
    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None,
                 timeout: float = 20.0) -> tuple[int, dict[str, Any]]:
        expected = getattr(self._ctx, "expected", None)
        if not isinstance(expected, dict) or not expected:
            raise ReceiverUnverified({"ok": False, "kind": self.prover.kind,
                                      "reason": "receiver_not_verified_before_credentials"})
        capability = self.prover.capability()
        if not capability.get("ok"):
            raise ReceiverUnverified({"ok": False, "kind": self.prover.kind,
                                      **capability})
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        connection = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            connection.connect()
            proof = self.prover.prove(connection.sock, expected)
            self._ctx.last_proof = proof
            if not proof.get("ok"):
                raise ReceiverUnverified(proof)
            headers = dict(CLIENT_HEADERS)
            headers["Authorization"] = f"Bearer {self.token}"
            if data is not None:
                headers["Content-Type"] = "application/json"
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            raw = response.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {"msg": raw[:500]}
            return response.status, body if isinstance(body, dict) else {"data": body}
        except ReceiverUnverified:
            raise
        except (OSError, http.client.HTTPException) as error:
            return 503, {"code": 503, "msg": type(error).__name__}
        finally:
            connection.close()

    def session(self) -> tuple[int, dict[str, Any]]:
        return self._request("GET", f"/api/v1/sessions/{self.session_id}")

    def prompt(self, content: str, prompt_id: str, metadata: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._request("POST", f"/api/v1/sessions/{self.session_id}/prompts",
                             {"content": [{"type": "text", "text": content}],
                              "prompt_id": prompt_id, "metadata": metadata})

    def message(self, message_id: str) -> tuple[int, dict[str, Any]]:
        return self._request("GET", f"/api/v1/sessions/{self.session_id}/messages/{message_id}")

    def prompts(self) -> tuple[int, dict[str, Any]]:
        return self._request("GET", f"/api/v1/sessions/{self.session_id}/prompts")

    def abort(self, prompt_id: str) -> tuple[int, dict[str, Any]]:
        # 原生 ID 可能含 /；严格单段路由必须整段百分号编码。
        encoded = quote(str(prompt_id), safe="")
        return self._request("POST", f"/api/v1/sessions/{self.session_id}/prompts/{encoded}:abort", {})


# ---------------------------------------------------------------------------
# 持久化登记：损坏账本识别 + 跨进程文件锁 + 原子写
# ---------------------------------------------------------------------------

class StateRegistryError(RuntimeError):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def _empty_state() -> dict[str, Any]:
    return {"deliveries": {}, "binding": {}}


def load_state_bytes(raw: bytes) -> tuple[dict[str, Any] | None, str]:
    """解析账本；损坏/不可读返回 (None, reason)，绝不降级为空账本。"""
    if not raw.strip():
        return None, "empty_ledger"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "decode_error"
    try:
        data = json.loads(text)
    except ValueError:
        return None, "invalid_json"
    if not isinstance(data, dict):
        return None, "ledger_not_object"
    deliveries = data.get("deliveries")
    if not isinstance(deliveries, dict):
        return None, "deliveries_not_object"
    for key, value in deliveries.items():
        if not isinstance(key, str) or not key:
            return None, "delivery_id_invalid"
        if not isinstance(value, dict):
            return None, "delivery_record_not_object"
        state = value.get("state")
        if state is not None and not isinstance(state, str):
            return None, "delivery_state_invalid"
    if "binding" in data and not isinstance(data.get("binding"), dict):
        return None, "binding_not_object"
    return data, ""


def load_state_file(path: Path) -> tuple[dict[str, Any] | None, str]:
    if not path.exists():
        return _empty_state(), "absent"
    try:
        raw = path.read_bytes()
    except OSError:
        return None, "read_error"
    data, reason = load_state_bytes(raw)
    if data is None:
        return None, reason or "unreadable"
    return data, "ok"


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        descriptor = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


class ProcessFileLock:
    """跨进程互斥锁：Windows msvcrt.locking / POSIX fcntl.flock（非阻塞重试）。"""

    def __init__(self, path: Path, timeout: float = 20.0) -> None:
        self.path = Path(path)
        self.timeout = timeout
        self._fd: int | None = None

    def __enter__(self) -> "ProcessFileLock":
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as error:
            raise StateRegistryError("state_directory_unwritable",
                                     f"{type(error).__name__}: {error}") from error
        try:
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    if os.name == "nt":
                        import msvcrt  # noqa: PLC0415
                        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl  # noqa: PLC0415
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise StateRegistryError(
                            "state_registry_busy",
                            "跨进程登记锁等待超时，禁止以空账本继续")
                    time.sleep(0.01)
        except BaseException:
            os.close(descriptor)
            raise
        self._fd = descriptor
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        descriptor = self._fd
        self._fd = None
        if descriptor is None:
            return
        try:
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt  # noqa: PLC0415
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl  # noqa: PLC0415
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(descriptor)


class BridgeState:
    """持久化投递状态；首次无账本与已有账本损坏严格区分。

    写路径固定为：跨进程文件锁 -> 重新读取磁盘账本 -> 内存副本变更 -> 原子写
    （临时文件 + fsync + os.replace + 目录 fsync）。因此登记一定先于宿主调用，
    同 ID 的并发/跨进程请求最多只有一次上游调用；等待者只会看到真实登记结果，
    登记失败时收到 503/not_sent 而不是假 duplicate。
    """

    STATUS_FRESH = "fresh"
    STATUS_OK = "ok"
    STATUS_UNREADABLE = "unreadable"

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + STATE_FILENAME_SUFFIX)
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.data: dict[str, Any] = _empty_state()
        self.status = self.STATUS_FRESH
        self.error = ""
        self.register_failures: dict[str, str] = {}
        self._stamp: tuple[int, int] | None = None
        self.initialized_path = self.path.with_name(self.path.name + ".initialized")
        data, reason = load_state_file(self.path)
        if data is None:
            self.status = self.STATUS_UNREADABLE
            self.error = reason or "unreadable"
        elif reason == "absent" and self.initialized_path.exists():
            # 初始化标记存在但账本整体遗失：不是首次初始化，必须待核/拒绝重发。
            self.status = self.STATUS_UNREADABLE
            self.error = "state_file_missing_after_initialization"
        else:
            self.data = data
            self.status = self.STATUS_FRESH if reason == "absent" else self.STATUS_OK
            self._remember_stamp()

    # ---- 读状态 -------------------------------------------------------
    @property
    def readable(self) -> bool:
        return self.status != self.STATUS_UNREADABLE

    def require_readable(self) -> None:
        if self.status == self.STATUS_UNREADABLE:
            raise StateRegistryError("state_registry_unreadable", self.error)

    def _remember_stamp(self) -> None:
        try:
            stat = self.path.stat()
        except OSError:
            self._stamp = None
            return
        self._stamp = (stat.st_mtime_ns, stat.st_size)

    def _mark_unreadable(self, reason: str) -> None:
        self.status = self.STATUS_UNREADABLE
        self.error = reason or "unreadable"

    def refresh(self) -> str:
        """文件变化时重新载入；损坏则进入 unreadable（不降级为空账本）。"""
        with self.lock:
            try:
                stat = self.path.stat()
            except FileNotFoundError:
                if self.status == self.STATUS_FRESH:
                    return self.status
                self._mark_unreadable("state_file_missing_after_start")
                self.changed.notify_all()
                return self.status
            except OSError:
                self._mark_unreadable("stat_error")
                self.changed.notify_all()
                return self.status
            stamp = (stat.st_mtime_ns, stat.st_size)
            if stamp == self._stamp and self.status != self.STATUS_FRESH:
                return self.status
            data, reason = load_state_file(self.path)
            if data is None:
                self._mark_unreadable(reason or "unreadable")
                self.changed.notify_all()
                return self.status
            self.data = data
            self.status = self.STATUS_OK
            self.error = ""
            self._stamp = stamp
            self.changed.notify_all()
            return self.status

    def _read_disk_locked(self) -> dict[str, Any]:
        """文件锁内读取权威账本；已有账本损坏/消失一律不可继续。"""
        data, reason = load_state_file(self.path)
        if data is not None:
            return data
        if reason == "absent" and self.status == self.STATUS_FRESH:
            return _empty_state()
        raise StateRegistryError("state_registry_unreadable",
                                 reason or "unreadable")

    def _atomic_write_locked(self, data: dict[str, Any]) -> None:
        raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp")
        descriptor: int | None = None
        try:
            descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            view = memoryview(raw)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
            os.fsync(descriptor)
            os.close(descriptor)
            descriptor = None
            for delay in (0.02, 0.05, 0.10, None):
                try:
                    os.replace(temporary, self.path)
                    break
                except OSError as error:
                    # Windows readers may briefly hold a handle that denies replacement.
                    if delay is None or getattr(error, "winerror", None) not in (5, 32, 33):
                        raise
                    time.sleep(delay)
            try:
                fd = os.open(str(self.initialized_path), os.O_WRONLY | os.O_CREAT, 0o600)
                try:
                    os.write(fd, b"1")
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                pass
            _fsync_directory(self.path.parent)
        except OSError as error:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            try:
                temporary.unlink()
            except OSError:
                pass
            raise StateRegistryError("state_registry_write_failed",
                                     type(error).__name__) from error

    def _mutate(self, mutator: Any) -> Any:
        """锁内读-改-写；mutator 必须无副作用。"""
        with self.lock:
            self.require_readable()
            try:
                with ProcessFileLock(self.lock_path):
                    data = self._read_disk_locked()
                    result = mutator(data)
                    self._atomic_write_locked(data)
            except StateRegistryError as error:
                if error.reason == "state_registry_unreadable":
                    self._mark_unreadable(error.detail or error.reason)
                self.changed.notify_all()
                raise
            self.data = data
            self.status = self.STATUS_OK
            self.error = ""
            self._remember_stamp()
            self.changed.notify_all()
            return result

    # ---- 写接口 -------------------------------------------------------
    def begin(self, delivery_id: str, value: dict[str, Any]) -> dict[str, Any]:
        """可靠登记 pending；返回 {status: created|existing|failed, ...}。"""
        if not isinstance(delivery_id, str) or not delivery_id:
            return {"status": "failed", "error": "invalid_delivery_id"}

        class _RegistrationFailed(Exception):
            def __init__(self, reason: str) -> None:
                super().__init__(reason)
                self.reason = reason

        def mutate(data: dict[str, Any]) -> dict[str, Any]:
            deliveries = data.setdefault("deliveries", {})
            existing = deliveries.get(delivery_id)
            if existing is not None:
                return {"status": "existing", "record": dict(existing)}
            failure = self.register_failures.get(delivery_id)
            if failure:
                # 首次登记失败后本进程绝不以空账本重试，避免等待者被诱导成假重复成功。
                raise _RegistrationFailed(failure)
            deliveries[delivery_id] = dict(value)
            return {"status": "created", "record": dict(value)}

        try:
            result = self._mutate(mutate)
        except _RegistrationFailed as failure:
            return {"status": "failed", "error": failure.reason,
                    "detail": "首次登记已失败；上游调用 0，不自动重试"}
        except StateRegistryError as error:
            with self.lock:
                self.register_failures[delivery_id] = error.reason
                self.changed.notify_all()
            return {"status": "failed", "error": error.reason,
                    "detail": error.detail}
        with self.lock:
            self.register_failures.pop(delivery_id, None)
            self.changed.notify_all()
        return result

    def put(self, delivery_id: str, value: dict[str, Any]) -> None:
        if not isinstance(delivery_id, str) or not delivery_id:
            raise StateRegistryError("invalid_delivery_id")

        def mutate(data: dict[str, Any]) -> None:
            data.setdefault("deliveries", {})[delivery_id] = dict(value)

        self._mutate(mutate)

    def set_binding(self, value: dict[str, Any]) -> None:
        def mutate(data: dict[str, Any]) -> None:
            data["binding"] = dict(value)

        self._mutate(mutate)

    def save(self) -> None:
        """把当前内存账本以原子写落盘（测试播种绑定/旧账本时使用）。"""
        payload = json.loads(json.dumps(self.data, ensure_ascii=False))

        def mutate(data: dict[str, Any]) -> None:
            data.clear()
            data.update(payload)

        self._mutate(mutate)

    # ---- 查询 ---------------------------------------------------------
    def get(self, delivery_id: str) -> dict[str, Any] | None:
        with self.lock:
            self.require_readable()
            self.refresh()
            record = (self.data.get("deliveries") or {}).get(delivery_id)
            return dict(record) if isinstance(record, dict) else None

    def deliveries_snapshot(self) -> list[dict[str, Any]]:
        with self.lock:
            self.require_readable()
            self.refresh()
            records = (self.data.get("deliveries") or {}).values()
            return [dict(record) for record in records if isinstance(record, dict)]

    def wait_settled(self, delivery_id: str, timeout: float) -> dict[str, Any]:
        """等待同 ID 登记落定；登记失败/账本损坏/超时都不得伪装成 duplicate 成功。"""
        deadline = time.monotonic() + max(0.0, timeout)
        with self.changed:
            while True:
                if self.status == self.STATUS_UNREADABLE:
                    return {"status": "unreadable", "error": self.error}
                failure = self.register_failures.get(delivery_id)
                if failure:
                    return {"status": "registration_failed", "error": failure}
                record = (self.data.get("deliveries") or {}).get(delivery_id)
                if isinstance(record, dict) and str(record.get("state") or "") != "pending":
                    return {"status": "settled", "record": dict(record)}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if isinstance(record, dict):
                        return {"status": "pending", "record": dict(record)}
                    return {"status": "absent"}
                self.changed.wait(min(remaining, 0.1))
                try:
                    self.refresh()
                except StateRegistryError:
                    return {"status": "unreadable", "error": self.error}


# ---------------------------------------------------------------------------
# 绑定：本地监听/实例身份 + 实际凭据连接接收方 + 可信读回
# ---------------------------------------------------------------------------

class BindingBlocked(RuntimeError):
    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__("binding_blocked")
        self.result = result


class Binding:
    """当前 Kimi Desktop 实例/回环入口/账户/工作区/指定会话的可信绑定。

    验证顺序固定为：回环地址 -> 当前监听归属（PID/启动时间/进程名）-> 凭据连接
    接收方证明 -> 带宿主凭据的可信读回（会话/工作区/账户）。监听缺失、端口换主、
    实例身份不符或接收方无法证明时，在任何带宿主凭据的请求之前失败，不写绑定、
    不投递、不取消。``check()`` 纯只读（只可能更新内存），建立/更新绑定只能走
    显式授权的 ``recheck()``（HTTP: POST /binding/recheck）。
    """

    IDENTITY = ("baseUrl", "port", "pid", "started", "name",
                "session", "workspace", "account")

    def __init__(self, config: dict[str, Any], client: KimiClient,
                 state: BridgeState) -> None:
        self.config = config
        self.client = client
        self.state = state
        self.mode = resolve_binding_mode(config)
        self.session_id = str(config.get("session_id")
                              or getattr(client, "session_id", "") or "")
        self.workspace = str(config.get("workspace") or "")
        self.account = str(config.get("account") or "")
        authorization = config.get("authorization")
        self.authorization = authorization if isinstance(authorization, dict) else {}
        self.transport: ReceiverProver = client.prover
        self.policy = {
            "synthetic_transport": bool(config.get("synthetic_transport") is True),
            "synthetic_authorized": bool(
                config.get("synthetic_transport") is True
                and os.environ.get(SYNTHETIC_TRANSPORT_ENV) == "1"),
        }

    # ---- 合成/真实策略 -------------------------------------------------
    def transport_authorization_error(self) -> str:
        if self.mode != "strict" and self.transport.kind != "synthetic":
            return "non_strict_binding_requires_synthetic_transport"
        if self.transport.kind == "synthetic":
            if not self.policy["synthetic_transport"]:
                return "synthetic_transport_not_declared"
            if not self.transport.authorized():
                return "synthetic_transport_not_authorized"
            return ""
        return ""

    def transport_authorization_ok(self) -> bool:
        return not self.transport_authorization_error()

    # ---- 本机监听 / 配置目标 ------------------------------------------
    def _listener(self, port: int) -> dict[str, Any]:
        if os.name != "nt":
            return {}
        script = (
            "$c=Get-NetTCPConnection -State Listen -LocalPort %d -ErrorAction SilentlyContinue | "
            "Select-Object -First 1; if($c){$p=Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue; "
            "[pscustomobject]@{pid=[int]$c.OwningProcess;name=if($p){$p.ProcessName}else{''};"
            "started=if($p){$p.StartTime.ToUniversalTime().ToString('o')}else{''};"
            "path=if($p){$p.Path}else{''};address=$c.LocalAddress}|ConvertTo-Json -Compress}" % port)
        try:
            proc = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                                  capture_output=True, text=True, timeout=8)
            raw = (proc.stdout or "").strip()
            return json.loads(raw) if raw else {}
        except (OSError, subprocess.SubprocessError, ValueError):
            return {}

    def _target(self) -> dict[str, Any]:
        raw = str(self.config.get("kimi_base_url") or "")
        parsed = urlparse(raw)
        try:
            port = int(parsed.port or 0)
        except (TypeError, ValueError):
            port = 0
        return {"baseUrl": raw, "host": str(parsed.hostname or "").lower(), "port": port}

    @staticmethod
    def _identity(value: dict[str, Any]) -> dict[str, Any]:
        def number(key: str) -> int:
            try:
                return int(value.get(key))
            except (TypeError, ValueError):
                return 0

        return {
            "baseUrl": str(value.get("baseUrl") or "").rstrip("/"),
            "port": number("port"), "pid": number("pid"),
            "started": str(value.get("started") or ""),
            "name": str(value.get("name") or ""),
            "session": str(value.get("session") or ""),
            "workspace": str(value.get("workspace") or ""),
            "account": str(value.get("account") or ""),
        }

    @staticmethod
    def _receiver_from(listener: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
        return {"baseUrl": target.get("baseUrl", ""), "port": target.get("port", 0),
                "pid": int(listener.get("pid") or 0),
                "started": str(listener.get("started") or ""),
                "name": str(listener.get("name") or ""),
                "address": str(listener.get("address") or "")}

    def _stored(self) -> dict[str, Any]:
        value = self.state.data.get("binding")
        return value if isinstance(value, dict) else {}

    def _stored_complete(self, value: dict[str, Any]) -> bool:
        return bool(value) and all(
            str(value.get(key) if value.get(key) is not None else "").strip() != ""
            for key in self.IDENTITY)

    def _local(self, compare_stored: bool, trace: list[str]) -> dict[str, Any]:
        target = self._target()
        result: dict[str, Any] = {"ok": False, "reasons": [], "listener": {},
                                  "target": target, "stored": self._stored(),
                                  "transportCapability": {}, "receiver": {},
                                  "capability": "BLOCKED"}
        if target["host"] not in LOOPBACK:
            result["reasons"] = ["base_url_not_loopback"]
            return result
        if target["port"] <= 0:
            result["reasons"] = ["base_url_invalid_port"]
            return result
        if self.mode != "strict":
            trace.append("synthetic_mode_skip_listener")
            result["transportCapability"] = self.transport.capability()
            result["receiver"] = {"port": target["port"],
                                  "baseUrl": target["baseUrl"], "synthetic": True}
            authorization_error = self.transport_authorization_error()
            if authorization_error:
                result["reasons"] = [authorization_error]
                return result
            result["ok"] = True
            result["capability"] = "SYNTHETIC"
            return result
        trace.append("listener_inspection")
        listener = self._listener(target["port"])
        listener = listener if isinstance(listener, dict) else {}
        result["listener"] = listener
        capability = self.transport.capability()
        result["transportCapability"] = capability
        trace.append("transport_capability")
        if not capability.get("ok"):
            result["reasons"] = ["connection_receiver_unverified"]
            result["detail"] = str(capability.get("reason") or "")
            return result
        if not listener or not listener.get("pid"):
            result["reasons"] = ["listener_missing"]
            return result
        name = str(listener.get("name") or "")
        if not name.lower().startswith("kimi"):
            result["reasons"] = ["listener_owner_not_kimi"]
            return result
        address = str(listener.get("address") or "").lower()
        if address and address not in LOOPBACK:
            result["reasons"] = ["listener_not_loopback"]
            return result
        result["receiver"] = self._receiver_from(listener, target)
        stored = result["stored"]
        if compare_stored and stored:
            if not self._stored_complete(stored):
                result["reasons"] = ["binding_incomplete_requires_recheck"]
                return result
            live = self._identity(self._receiver_from(listener, target))
            expected = self._identity(stored)
            labels = {"baseUrl": "base_url_changed", "port": "port_changed",
                      "pid": "listener_pid_changed", "started": "listener_started_changed",
                      "name": "listener_name_changed"}
            changed = [labels[key] for key in labels if live[key] != expected[key]]
            if changed:
                result["reasons"] = changed + ["binding_identity_changed"]
                return result
        result["ok"] = True
        result["capability"] = ("SYNTHETIC" if self.transport.kind == "synthetic"
                                else "VERIFIED")
        return result

    # ---- 证据 ---------------------------------------------------------
    @staticmethod
    def _receiver_digest(receiver: dict[str, Any]) -> str:
        return digest_of(receiver or {})

    def _evidence(self, trace: list[str], before: dict[str, Any],
                  after: dict[str, Any], local: dict[str, Any],
                  proof: dict[str, Any] | None = None) -> dict[str, Any]:
        receiver = local.get("receiver") or {}
        capability = local.get("transportCapability") or {}
        effective_proof = proof if proof is not None else self.client.last_proof
        return {
            "callOrder": list(trace),
            "receiver": receiver,
            "receiverDigest": self._receiver_digest(receiver),
            "transport": {
                "kind": self.transport.kind,
                "authorized": self.transport_authorization_ok(),
                "authorizationError": self.transport_authorization_error(),
                "method": str(capability.get("method") or ""),
                "proof": effective_proof,
            },
            "bindingFile": {"before": before, "after": after},
            "observedAt": now_iso(),
        }

    def _result(self, local: dict[str, Any], stored: dict[str, Any], *, status: str,
                reasons: list[str], readback: dict[str, Any] | None = None,
                current: dict[str, Any] | None = None,
                account_verified: bool = False, rechecked: bool = False,
                written: bool = False, trace: list[str] | None = None,
                before: dict[str, Any] | None = None,
                after: dict[str, Any] | None = None,
                proof: dict[str, Any] | None = None) -> dict[str, Any]:
        trace = trace or []
        before = before if before is not None else snapshot_file(self.state.path)
        after = after if after is not None else snapshot_file(self.state.path)
        local = dict(local)
        if self.mode == "strict" and local.get("ok"):
            capability = local.get("capability")
            if capability not in ("BLOCKED", "SYNTHETIC", "VERIFIED"):
                capability = "BLOCKED"
            local["capability"] = capability
        if status in ("blocked", "invalid"):
            local["capability"] = "BLOCKED"
        return {
            "status": status,
            "reasons": list(reasons),
            "bound": status == "valid" and self._stored_complete(stored),
            "binding": stored if isinstance(stored, dict) else {},
            "current": current if isinstance(current, dict)
            else self._current(local, readback),
            "accountVerified": bool(account_verified),
            "authorization": dict(self.authorization),
            "mode": self.mode,
            "enforced": self.mode == "strict",
            "readOnly": not written,
            "rechecked": bool(rechecked),
            "written": bool(written),
            "capability": local.get("capability") or "BLOCKED",
            "evidence": self._evidence(trace, before, after, local, proof),
            "observedAt": now_iso(),
        }

    # ---- 带宿主凭据的可信读回 ------------------------------------------
    @staticmethod
    def _first_text(container: dict[str, Any], keys: tuple[str, ...]) -> str:
        for key in keys:
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    @classmethod
    def _account_from(cls, container: dict[str, Any]) -> str:
        text = cls._first_text(container, ("account", "account_id", "accountId",
                                           "user_account"))
        if text:
            return text
        for key in ("user", "owner", "account"):
            value = container.get(key)
            if isinstance(value, dict):
                text = cls._first_text(value, ("account", "account_id", "id", "name"))
                if text:
                    return text
        return ""

    def _expected_receiver(self, local: dict[str, Any]) -> dict[str, Any]:
        if self.mode != "strict":
            target = local.get("target") or {}
            return {"synthetic": True, "port": target.get("port", 0),
                    "baseUrl": target.get("baseUrl", "")}
        return dict(local.get("receiver") or {})

    @contextlib.contextmanager
    def host_call(self, trace: list[str] | None = None) -> Iterator[dict[str, Any]]:
        """带宿主凭据的调用作用域：先核对实例/监听/接收方能力，再绑定本次连接期望。"""
        local = self.enforce_for_use(trace)
        if not local.get("ok"):
            raise BindingBlocked(local)
        if trace is not None:
            trace.append("credential_scope")
        self.client.begin_credential_call(self._expected_receiver(local))
        try:
            yield local
        finally:
            self.client.end_credential_call()

    def _readback(self, local: dict[str, Any], trace: list[str]) -> dict[str, Any]:
        """在刚完成的本地核对结果之上发可信读回；每条连接仍先证明接收方。"""
        if trace is not None:
            trace.append("credential_scope")
        self.client.begin_credential_call(self._expected_receiver(local))
        try:
            status, body = self.client.session()
        except ReceiverUnverified as error:
            trace.append("receiver_proof")
            return {"error": True, "receiverUnverified": True,
                    "proof": error.proof, "status": 0,
                    "session": "", "workspace": "", "account": ""}
        if self.client.last_proof is not None:
            trace.append("receiver_proof")
        trace.append("host_readback")
        if status != 200 or not isinstance(body, dict) or body.get("code") != 0:
            return {"error": True, "status": status,
                    "session": "", "workspace": "", "account": ""}
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        return {"error": False, "status": status,
                "session": self._first_text(data, ("id", "session_id", "sessionId")),
                "workspace": self._first_text(data, ("workspace_id", "workspace",
                                                      "workspaceId")),
                "account": self._account_from(data) or self._account_from(body)}

    def _current(self, local: dict[str, Any],
                 readback: dict[str, Any] | None = None) -> dict[str, Any]:
        listener = local.get("listener") or {}
        target = local.get("target") or {}
        readback = readback or {}
        return {"baseUrl": target.get("baseUrl", ""), "port": target.get("port", 0),
                "pid": listener.get("pid"), "started": listener.get("started") or "",
                "name": listener.get("name") or "",
                "session": readback.get("session") or "",
                "workspace": readback.get("workspace") or "",
                "account": readback.get("account") or "",
                "receiverDigest": self._receiver_digest(
                    local.get("receiver") or {}),
                "observedAt": now_iso()}

    def _verified(self, local: dict[str, Any], stored: dict[str, Any],
                  readback: dict[str, Any],
                  compare_stored: bool = True) -> tuple[dict[str, Any] | None,
                                                        dict[str, Any]]:
        """读回后核对会话/工作区/账户；返回 (失败结果, current)。"""
        current = self._current(local, readback)
        if readback.get("error"):
            return self._result(local, stored, status="invalid",
                                reasons=["session_unavailable"],
                                readback=readback, current=current), current
        reasons: list[str] = []
        account_verified = False
        if not readback["session"] or readback["session"] != self.session_id:
            reasons.append("session_mismatch")
        if not readback["workspace"] or readback["workspace"] != self.workspace:
            reasons.append("workspace_mismatch")
        if self.mode == "strict":
            if not readback["account"]:
                reasons.append("account_unverified")
            elif readback["account"] != self.account:
                reasons.append("account_mismatch")
            else:
                account_verified = True
        else:
            account_verified = bool(readback["account"]) and readback["account"] == self.account
        if reasons:
            status = "blocked" if reasons == ["account_unverified"] else "invalid"
            return self._result(local, stored, status=status, reasons=reasons,
                                readback=readback, current=current,
                                account_verified=account_verified), current
        if compare_stored and self.mode == "strict" and stored and self._stored_complete(stored):
            live = self._identity(current)
            expected = self._identity(stored)
            labels = {"session": "binding_session_changed",
                      "workspace": "binding_workspace_changed",
                      "account": "binding_account_changed"}
            changed = [labels[key] for key in labels if live[key] != expected[key]]
            if changed:
                return self._result(local, stored, status="invalid",
                                    reasons=changed + ["binding_identity_changed"],
                                    readback=readback, current=current,
                                    account_verified=account_verified), current
        return None, current

    # ---- 公开核对接口 ---------------------------------------------------
    def check(self) -> dict[str, Any]:
        """纯只读核对：监听/接收方能力/会话/工作区/账户，永不写绑定文件。"""
        trace: list[str] = []
        before = snapshot_file(self.state.path)
        try:
            self.state.refresh()
            self.state.require_readable()
        except StateRegistryError as error:
            local = {"ok": False, "reasons": ["state_registry_unreadable"],
                     "capability": "BLOCKED", "receiver": {},
                     "transportCapability": {"ok": False, "reason": error.reason}}
            return self._result(local, {}, status="blocked",
                                reasons=["state_registry_unreadable"],
                                trace=trace, before=before,
                                after=snapshot_file(self.state.path))
        stored = self._stored()
        local = self._local(True, trace)
        if not local["ok"]:
            reasons = list(local["reasons"])
            if any(reason in ("non_strict_binding_requires_synthetic_transport",
                              "synthetic_transport_not_declared",
                              "synthetic_transport_not_authorized")
                   for reason in reasons):
                status = "blocked"
            elif local.get("capability") == "BLOCKED" and \
                    "connection_receiver_unverified" in reasons:
                status = "blocked"
            else:
                status = "invalid"
            return self._result(local, stored, status=status, reasons=reasons,
                                trace=trace, before=before,
                                after=snapshot_file(self.state.path))
        if self.mode != "strict":
            return self._result(local, stored, status="unverified",
                                reasons=["binding_mode_not_strict_synthetic"],
                                trace=trace, before=before,
                                after=snapshot_file(self.state.path))
        readback = self._readback(local, trace)
        if readback.get("receiverUnverified"):
            local = {**local, "ok": False, "capability": "BLOCKED",
                     "reasons": ["connection_receiver_unverified"]}
            return self._result(local, stored, status="blocked",
                                reasons=["connection_receiver_unverified"],
                                trace=trace, before=before,
                                after=snapshot_file(self.state.path),
                                proof=readback.get("proof"))
        if readback.get("bindingBlocked"):
            blocked = readback["bindingBlocked"]
            return self._result(blocked, stored, status="invalid",
                                reasons=list(blocked.get("reasons") or []),
                                trace=trace, before=before,
                                after=snapshot_file(self.state.path))
        failure, current = self._verified(local, stored, readback)
        if failure is not None:
            failure["evidence"]["bindingFile"]["before"] = before
            failure["evidence"]["bindingFile"]["after"] = snapshot_file(self.state.path)
            failure["evidence"]["callOrder"] = list(trace)
            failure["evidence"]["receiver"] = local.get("receiver") or {}
            failure["evidence"]["receiverDigest"] = self._receiver_digest(
                local.get("receiver") or {})
            failure["evidence"]["transport"]["proof"] = self.client.last_proof
            if failure.get("status") in ("blocked", "invalid"):
                failure["capability"] = "BLOCKED"
            return failure
        return self._result(local, stored, status="valid", reasons=[],
                            readback=readback, current=current,
                            account_verified=bool(readback.get("account")),
                            trace=trace, before=before,
                            after=snapshot_file(self.state.path))

    def recheck(self) -> dict[str, Any]:
        """显式授权建立/更新绑定；未授权/验证失败时绝不写绑定文件。"""
        trace: list[str] = []
        before = snapshot_file(self.state.path)
        if not self.authorization:
            local = {"ok": False, "reasons": ["authorization_required"],
                     "capability": "BLOCKED", "receiver": {},
                     "transportCapability": {}}
            return self._result(local, {}, status="blocked",
                                reasons=["authorization_required"],
                                trace=trace, before=before, after=before)
        authorization_error = self.transport_authorization_error()
        if authorization_error:
            local = {"ok": False, "reasons": [authorization_error],
                     "capability": "BLOCKED", "receiver": {},
                     "transportCapability": self.transport.capability()}
            return self._result(local, self._stored(), status="blocked",
                                reasons=[authorization_error],
                                trace=trace, before=before, after=before)
        try:
            self.state.refresh()
            self.state.require_readable()
        except StateRegistryError:
            local = {"ok": False, "reasons": ["state_registry_unreadable"],
                     "capability": "BLOCKED", "receiver": {},
                     "transportCapability": {}}
            return self._result(local, {}, status="blocked",
                                reasons=["state_registry_unreadable"],
                                trace=trace, before=before,
                                after=snapshot_file(self.state.path))
        local = self._local(False, trace)
        stored = local.get("stored") or {}
        if not local["ok"]:
            status = "blocked" if local.get("capability") == "BLOCKED" else "invalid"
            return self._result(local, stored, status=status,
                                reasons=list(local["reasons"]), trace=trace,
                                before=before,
                                after=snapshot_file(self.state.path))
        if self.mode != "strict":
            return self._result(local, stored, status="blocked",
                                reasons=["recheck_requires_strict_mode"],
                                trace=trace, before=before,
                                after=snapshot_file(self.state.path))
        readback = self._readback(local, trace)
        if readback.get("receiverUnverified"):
            local = {**local, "ok": False, "capability": "BLOCKED",
                     "reasons": ["connection_receiver_unverified"]}
            return self._result(local, stored, status="blocked",
                                reasons=["connection_receiver_unverified"],
                                trace=trace, before=before,
                                after=snapshot_file(self.state.path),
                                proof=readback.get("proof"))
        if readback.get("bindingBlocked"):
            blocked = readback["bindingBlocked"]
            return self._result(blocked, stored, status="invalid",
                                reasons=list(blocked.get("reasons") or []),
                                trace=trace, before=before,
                                after=snapshot_file(self.state.path))
        failure, current = self._verified(local, stored, readback, compare_stored=False)
        if failure is not None:
            failure["evidence"]["bindingFile"]["before"] = before
            failure["evidence"]["bindingFile"]["after"] = snapshot_file(self.state.path)
            failure["evidence"]["callOrder"] = list(trace)
            failure["evidence"]["receiver"] = local.get("receiver") or {}
            failure["evidence"]["receiverDigest"] = self._receiver_digest(
                local.get("receiver") or {})
            failure["evidence"]["transport"]["proof"] = self.client.last_proof
            return failure
        record = {key: current[key] for key in self.IDENTITY}
        record["checkedAt"] = now_iso()
        record["authorization"] = dict(self.authorization)
        record["transport"] = {"kind": self.transport.kind}
        record["receiverDigest"] = self._receiver_digest(local.get("receiver") or {})
        record["callOrder"] = list(trace) + ["binding_write"]
        record["proof"] = self.client.last_proof
        try:
            self.state.set_binding(record)
        except StateRegistryError as error:
            local = {**local, "ok": False, "capability": "BLOCKED"}
            after = snapshot_file(self.state.path)
            result = self._result(local, stored, status="blocked",
                                  reasons=[error.reason], trace=trace,
                                  before=before, after=after)
            result["registryError"] = error.reason
            return result
        after = snapshot_file(self.state.path)
        return self._result(local, record, status="valid", reasons=[],
                            readback=readback, current=current,
                            account_verified=True, rechecked=True, written=True,
                            trace=trace + ["binding_write"], before=before,
                            after=after)

    def enforce_for_use(self, trace: list[str] | None = None) -> dict[str, Any]:
        """每次带宿主凭据的调用前重新核对（无长缓存）。"""
        trace = trace if trace is not None else []
        try:
            self.state.refresh()
            self.state.require_readable()
        except StateRegistryError as error:
            return {"ok": False, "reasons": ["state_registry_unreadable"],
                    "capability": "BLOCKED", "receiver": {},
                    "detail": error.detail, "transportCapability": {}}
        local = self._local(True, trace)
        if not local.get("ok"):
            return local
        authorization_error = self.transport_authorization_error()
        if authorization_error:
            return {**local, "ok": False, "reasons": [authorization_error],
                    "capability": "BLOCKED"}
        if self.mode == "strict":
            stored = self._stored()
            if not stored:
                return {**local, "ok": False, "reasons": ["binding_missing"],
                        "capability": "BLOCKED"}
            if not self._stored_complete(stored):
                return {**local, "ok": False,
                        "reasons": ["binding_incomplete_requires_recheck"],
                        "capability": "BLOCKED"}
        return local


# ---------------------------------------------------------------------------
# 停写读回的逐轮独立评估（纯函数，便于测试与证据核对）
# ---------------------------------------------------------------------------

def evaluate_stop_readback(data: Any, attempt: str, readback_started: str,
                           readback_observed: str) -> dict[str, Any]:
    """单轮读回评估：所有条件都在本轮重新计算，绝不跨轮沿用 ok。"""
    reasons: list[str] = []
    evidence: dict[str, Any] = {
        "readbackStartedAt": readback_started,
        "readbackObservedAt": readback_observed,
        "attemptNo": attempt,
    }
    if not isinstance(data, dict):
        return {"ok": False, "reasons": ["readback_not_object"], "evidence": evidence}
    attempt_fields = [key for key in ("attempt", "attempt_id", "attemptNo", "attempt_no")
                      if key in data and data.get(key) is not None]
    if not attempt_fields:
        reasons.append("attempt_field_missing")
    for key in attempt_fields:
        if str(data.get(key)) != str(attempt):
            reasons.append("attempt_mismatch")
    busy = data.get("busy")
    main_turn = data.get("main_turn_active")
    evidence["busy"] = busy
    evidence["mainTurnActive"] = main_turn
    if "busy" not in data:
        reasons.append("main_turn_field_missing")
    elif busy is not False:
        reasons.append("main_turn_not_stopped")
    if "main_turn_active" not in data:
        reasons.append("main_turn_field_missing")
    elif main_turn is not False:
        reasons.append("main_turn_active_not_stopped")
    queue = data.get("queue")
    if not isinstance(queue, list):
        queue = data.get("pending_prompts")
    if not isinstance(queue, list):
        reasons.append("queue_state_missing")
        evidence["queueLength"] = None
    else:
        evidence["queueLength"] = len(queue)
        if queue:
            reasons.append("queue_not_empty")
    expected = data.get("expectedSubtaskIds")
    children = data.get("subtasks")
    pending = data.get("pendingWrites", None)
    evidence["pendingWrites"] = pending
    evidence["expectedSubtaskIds"] = expected if isinstance(expected, list) else None
    if not isinstance(expected, list) or not expected:
        reasons.append("expected_subtasks_missing_or_empty")
    else:
        expected_ids = [str(item) for item in expected]
        if len(set(expected_ids)) != len(expected_ids):
            reasons.append("expected_subtask_duplicate")
        evidence["expectedSubtaskIds"] = expected_ids
    stop_times: list[datetime] = []
    child_ids: list[str] = []
    child_states: list[str] = []
    if not isinstance(children, list):
        reasons.append("subtasks_missing")
    else:
        for item in children:
            if not isinstance(item, dict):
                reasons.append("subtask_not_object")
                continue
            child_id = str(item.get("id") or item.get("subtask_id") or "")
            child_ids.append(child_id)
            state = str(item.get("state") or item.get("status") or "").lower()
            child_states.append(state)
            if state not in STOP_TERMINAL_CHILD_STATES:
                reasons.append("subtask_not_terminal")
            for key in ("attempt", "attempt_id", "attempt_no", "attemptNo"):
                if key in item and item.get(key) is not None:
                    if str(item.get(key)) != str(attempt):
                        reasons.append("subtask_attempt_mismatch")
            stamp = None
            for key in ("stoppedAt", "stopped_at", "updatedAt", "updated_at",
                        "stateChangedAt", "finishedAt", "finished_at"):
                if isinstance(item.get(key), str):
                    stamp = item.get(key)
                    break
            parsed = parse_iso_datetime(stamp)
            if parsed is None:
                reasons.append("subtask_stop_write_missing")
            else:
                stop_times.append(parsed)
        evidence["childIds"] = child_ids
        evidence["childStates"] = child_states
        if isinstance(expected, list) and expected:
            expected_ids = [str(item) for item in expected]
            if sorted(child_ids) != sorted(expected_ids):
                reasons.append("subtask_set_mismatch")
    if not isinstance(pending, int) or isinstance(pending, bool):
        reasons.append("pending_writes_not_integer")
    elif pending != 0:
        reasons.append("pending_writes_nonzero")
    if stop_times:
        try:
            last_stop = max(stop_times)
        except TypeError:
            last_stop = None
            reasons.append("stop_timezone_inconsistent")
        started = parse_iso_datetime(readback_started)
        if last_stop is not None:
            evidence["lastSubtaskStopWriteAt"] = last_stop.isoformat()
        if started is None:
            reasons.append("readback_time_invalid")
        elif last_stop is not None:
            try:
                if not started > last_stop:
                    reasons.append("readback_before_last_subtask_stop")
                else:
                    evidence["readbackLaterThanLastSubtaskStop"] = True
            except TypeError:
                reasons.append("stop_timezone_inconsistent")
    unique_reasons = list(dict.fromkeys(reasons))
    evidence["reasons"] = unique_reasons
    return {"ok": not unique_reasons, "reasons": unique_reasons, "evidence": evidence}


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "trisession-kimi-hostbridge/0.2"
    config: dict[str, Any] = {}
    state: BridgeState
    token: str = ""
    client: KimiClient
    binding: Binding

    def log_message(self, fmt: str, *args: Any) -> None:
        # 不记录 Authorization / 请求正文。
        super().log_message(fmt, *args)

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        expected = f"Bearer {self.token}" if self.token else ""
        return bool(expected) and hmac.compare_digest(header, expected)

    def _body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else None
        except (ValueError, OSError):
            return None

    # ---- 门控 ----------------------------------------------------------
    def _transport_gate(self) -> bool:
        error = self.binding.transport_authorization_error()
        if not error:
            return True
        self._send(403, {"error": error, "capability": "BLOCKED",
                         "mode": self.binding.mode,
                         "detail": "非 strict 绑定/合成 transport 必须显式合成开关；"
                                   "真实缺省一律 strict 且必须能证明凭据连接接收方"})
        return False

    def _state_gate(self) -> bool:
        try:
            self.state.refresh()
            self.state.require_readable()
            return True
        except StateRegistryError as error:
            self._send(503, {"error": error.reason, "state": "not_sent",
                             "deliveryStatus": "unknown",
                             "detail": error.detail or
                                       "账本损坏/不可读；不以空账本继续，不自动补发"})
            return False

    def _delivery_gate(self) -> bool:
        if self.binding.transport.kind == "synthetic":
            # 显式合成 transport（config + 环境开关）下允许对合成上游投递/取消。
            return True
        if os.environ.get(REAL_DELIVERY_ENV) != "1":
            self._send(403, {"error": "real_delivery_disabled", "capability": "BLOCKED"})
            return False
        return True

    def _binding_gate(self) -> dict[str, Any] | None:
        """严格模式必须已有可信绑定；返回 None 表示放行。"""
        if self.binding.mode != "strict":
            return None
        try:
            state = self.binding.check()
        except StateRegistryError as error:
            return {"status": "blocked", "reasons": [error.reason],
                    "capability": "BLOCKED"}
        if state.get("status") == "valid" and state.get("bound"):
            return None
        return state

    # ---- 读回 / 回执 ----------------------------------------------------
    def _response_payload(self, record: dict[str, Any], state: str,
                          evidence: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"delivery_id": record.get("delivery_id"), "state": state,
                "host_status": state, "receipt": record,
                "native_prompt_id": record.get("native_prompt_id", ""),
                "evidence": evidence or {}}

    def _persist(self, record: dict[str, Any]) -> str:
        """落盘终态；失败返回 registry error（调用方不得谎报成功）。"""
        try:
            self.state.put(str(record.get("delivery_id") or ""), record)
            return ""
        except StateRegistryError as error:
            return error.reason

    def _verify_message(self, message_id: str, native_prompt_id: str,
                        trace: list[str], evidence: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        try:
            with self.binding.host_call(trace):
                status, body = self.client.message(message_id)
        except BindingBlocked as error:
            return "unknown", {**evidence, "reason": "binding_invalid",
                               "binding": error.result}
        except ReceiverUnverified as error:
            return "unknown", {**evidence, "reason": "connection_receiver_unverified",
                               "proof": error.proof}
        if self.client.last_proof is not None and "receiver_proof" not in trace:
            trace.append("receiver_proof")
        trace.append("host_message_readback")
        evidence = {**evidence, "messageId": message_id,
                    "messageStatus": status}
        if status != 200 or not isinstance(body, dict) or body.get("code") != 0:
            return "unknown", {**evidence, "reason": "message_unavailable"}
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        actual = str(data.get("id") or data.get("message_id") or "")
        if not actual or actual != message_id:
            return "unknown", {**evidence, "reason": "message_identity_mismatch",
                               "actualMessageId": actual}
        session = str(data.get("session_id") or data.get("sessionId") or "")
        if not session:
            return "unknown", {**evidence, "reason": "message_session_missing",
                               "messageSession": ""}
        if session != self.client.session_id:
            return "unknown", {**evidence, "reason": "message_session_mismatch",
                               "messageSession": session}
        prompt_ids = data.get("prompt_ids")
        evidence = {**evidence, "promptIds": prompt_ids if isinstance(prompt_ids, list) else None,
                    "messageSession": session}
        if not isinstance(prompt_ids, list) or not prompt_ids:
            return "unknown", {**evidence, "reason": "message_prompt_ids_missing"}
        text_ids = [str(item) for item in prompt_ids
                    if isinstance(item, (str, int))]
        if len(text_ids) != len(prompt_ids):
            return "unknown", {**evidence, "reason": "message_prompt_ids_invalid"}
        unique = set(text_ids)
        if native_prompt_id not in unique:
            return "unknown", {**evidence, "reason": "message_prompt_mismatch"}
        if len(unique) != 1:
            return "unknown", {**evidence, "reason": "message_prompt_ambiguous"}
        return "delivered", {**evidence, "reason": "native_prompt_message_confirmed"}

    def _host_readback(self, record: dict[str, Any],
                       trace: list[str] | None = None) -> tuple[str, dict[str, Any]]:
        """只按宿主原生身份确认；无法唯一归属时保持 unknown/queued。"""
        trace = trace if trace is not None else []
        delivery_id = str(record.get("delivery_id") or "")
        native_prompt_id = str(record.get("native_prompt_id") or "")
        evidence: dict[str, Any] = {"deliveryId": delivery_id,
                                    "nativePromptId": native_prompt_id,
                                    "reason": ""}
        if not native_prompt_id:
            return "unknown", {**evidence, "reason": "native_prompt_id_missing"}
        if native_prompt_id == delivery_id:
            return "unknown", {**evidence, "reason": "native_prompt_id_is_local_alias"}
        message_id = str(record.get("message_id") or "")
        if message_id:
            return self._verify_message(message_id, native_prompt_id, trace, evidence)
        try:
            with self.binding.host_call(trace):
                status, body = self.client.prompts()
        except BindingBlocked as error:
            return "unknown", {**evidence, "reason": "binding_invalid",
                               "binding": error.result}
        except ReceiverUnverified as error:
            return "unknown", {**evidence, "reason": "connection_receiver_unverified",
                               "proof": error.proof}
        if self.client.last_proof is not None and "receiver_proof" not in trace:
            trace.append("receiver_proof")
        trace.append("host_prompts_readback")
        if status != 200 or not isinstance(body, dict) or body.get("code") != 0:
            return "unknown", {**evidence, "reason": "prompts_unavailable"}
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        entries: list[dict[str, Any]] = []
        for key in ("active", "queued", "pending"):
            value = data.get(key)
            if isinstance(value, dict):
                entries.append(value)
            elif isinstance(value, list):
                entries.extend(item for item in value if isinstance(item, dict))
        for entry in entries:
            if str(entry.get("prompt_id") or entry.get("id") or "") != native_prompt_id:
                continue
            found_message = str(entry.get("user_message_id") or entry.get("message_id") or "")
            if found_message:
                record["message_id"] = found_message
                return self._verify_message(found_message, native_prompt_id,
                                            trace, evidence)
            state = str(entry.get("status") or entry.get("state") or "").lower()
            if state in ("queued", "pending"):
                return "queued", {**evidence, "reason": "host_reports_queued",
                                  "hostState": state}
            return "unknown", {**evidence, "reason": "prompt_without_message_identity",
                               "hostState": state}
        return "unknown", {**evidence, "reason": "native_prompt_not_found"}

    # ---- GET -----------------------------------------------------------
    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            self._health()
            return
        if path == "/binding":
            if not self._authorized():
                self._send(401, {"error": "unauthorized"})
                return
            if not self._transport_gate():
                return
            if not self._state_gate():
                return
            self._send(200, self.binding.check())
            return
        if path.startswith("/receipt/"):
            self._receipt(unquote(path.split("/receipt/", 1)[1]))
            return
        self._send(404, {"error": "not_found"})

    def _health(self) -> None:
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        if not self._transport_gate():
            return
        if not self._state_gate():
            return
        binding_state = self._binding_gate()
        if binding_state is not None:
            self._send(409, {"error": "binding_invalid", "binding": binding_state,
                             "capability": binding_state.get("capability", "BLOCKED")})
            return
        # 非 strict（显式合成）没有绑定契约，用 check() 的 unverified 结果作为健康证据。
        binding_state = self.binding.check()
        try:
            with self.binding.host_call():
                status, body = self.client.session()
        except BindingBlocked as error:
            self._send(409, {"error": "binding_invalid", "binding": error.result,
                             "capability": "BLOCKED"})
            return
        except ReceiverUnverified as error:
            self._send(409, {"error": "connection_receiver_unverified",
                             "capability": "BLOCKED", "evidence": error.proof})
            return
        if status != 200 or not isinstance(body, dict) or body.get("code") != 0:
            self._send(503, {"error": "kimi_session_unavailable", "status": status,
                             "detail": str(body.get("msg") or "")[:200]})
            return
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        self._send(200, {
            "host": self.config["host"], "account": self.config["account"],
            "workspace": data.get("workspace_id") or self.config["workspace"],
            "session_id": self.client.session_id,
            "host_version": self.config["host_version"],
            "kimi_server_version": self.config.get("server_version", ""),
            "session_title": data.get("title", ""),
            "busy": bool(data.get("busy")),
            "capabilities": ["deliver", "readback", "stop"],
            "auth": "local-token-loopback",
            "binding": binding_state,
            "capability": binding_state.get("capability", "BLOCKED"),
            "transport": binding_state.get("evidence", {}).get("transport", {}),
            "proof": self.client.last_proof,
            "observed_at": now_iso(),
        })

    def _receipt(self, delivery_id: str) -> None:
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        if not self._transport_gate():
            return
        if not self._state_gate():
            return
        binding_state = self._binding_gate()
        if binding_state is not None:
            self._send(409, {"error": "binding_invalid", "binding": binding_state,
                             "capability": binding_state.get("capability", "BLOCKED")})
            return
        try:
            record = self.state.get(delivery_id)
        except StateRegistryError as error:
            self._send(503, {"error": error.reason, "state": "not_sent",
                             "delivery_id": delivery_id})
            return
        if not record:
            self._send(404, {"error": "unknown_delivery"})
            return
        if (record.get("host") != self.config["host"]
                or record.get("session_id") != self.client.session_id
                or record.get("account") != self.config["account"]
                or record.get("workspace") != self.config["workspace"]):
            self._send(403, {"error": "target_mismatch"})
            return
        trace: list[str] = []
        try:
            readback_state, evidence = self._host_readback(record, trace)
        except StateRegistryError as error:
            self._send(503, {"error": error.reason, "state": "not_sent",
                             "delivery_id": delivery_id})
            return
        record["state"] = readback_state
        record["host_status"] = readback_state
        record["readback_at"] = now_iso()
        record["readback_evidence"] = evidence
        registry_error = self._persist(record)
        payload = self._response_payload(record, readback_state, evidence)
        payload["callOrder"] = trace
        if registry_error:
            payload["registryError"] = registry_error
            self._send(503, {**payload, "state": "unknown",
                             "error": registry_error})
            return
        self._send(200, payload)

    # ---- POST ----------------------------------------------------------
    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/deliver":
            self._deliver()
            return
        if path == "/stop":
            self._stop()
            return
        if path == "/binding/recheck":
            self._recheck_binding()
            return
        self._send(404, {"error": "not_found"})

    @staticmethod
    def _request_sha(envelope: dict[str, Any]) -> str:
        keys = ("host", "account", "workspace", "session_id", "task_id", "attempt_no",
                "dispatch_id", "delivery_id", "kind", "title", "task_title", "scope",
                "task_role", "write_scope", "from_role", "msg_id", "body")
        return hashlib.sha256(canonical({key: envelope.get(key) for key in keys}).encode("utf-8")).hexdigest()

    def _target_matches(self, envelope: dict[str, Any]) -> bool:
        return (envelope.get("host") == self.config["host"]
                and envelope.get("session_id") == self.client.session_id
                and envelope.get("account") == self.config["account"]
                and envelope.get("workspace") == self.config["workspace"])

    def _recheck_binding(self) -> None:
        """Bearer + config authorization + 请求体 authorization 三者同时有效。"""
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        if not self._transport_gate():
            return
        authorization = self.binding.authorization
        if not authorization:
            self._send(403, {"error": "authorization_required",
                             "detail": "config authorization 缺失；建立/更新绑定须显式授权"})
            return
        body = self._body()
        if body is None:
            self._send(400, {"error": "bad_json"})
            return
        if "authorization" not in body or body.get("authorization") is None:
            self._send(403, {"error": "authorization_required_body",
                             "detail": "显式 recheck 必须在请求体重复授权凭据"})
            return
        if body.get("authorization") != authorization:
            self._send(403, {"error": "authorization_mismatch"})
            return
        try:
            result = self.binding.recheck()
        except StateRegistryError as error:
            self._send(503, {"error": error.reason, "state": "not_sent",
                             "written": False})
            return
        status = 200 if result.get("written") else 409
        self._send(status, result)

    def _replay(self, record: dict[str, Any], target_ok: bool,
                request_sha: str) -> None:
        delivery_id = str(record.get("delivery_id") or "")
        if not target_ok:
            self._send(403, {"error": "target_mismatch"})
            return
        if str(record.get("request_sha256") or "") != request_sha:
            self._send(409, {"error": "delivery_conflict",
                             "detail": "同一 delivery_id 的请求内容或归属已变化；"
                                       "新投递 0，不自动补发"})
            return
        current_state = str(record.get("state") or "")
        if current_state == "pending":
            timeout = float(self.config.get("settle_timeout")
                            or DEFAULT_SETTLE_TIMEOUT)
            outcome = self.state.wait_settled(delivery_id, timeout)
            if outcome.get("status") == "unreadable":
                self._send(503, {"error": "state_registry_unreadable",
                                 "state": "not_sent", "delivery_id": delivery_id,
                                 "detail": "账本不可读，无法证明是否已投递；不重发"})
                return
            if outcome.get("status") == "registration_failed":
                self._send(503, {"error": outcome.get("error") or "registration_failed",
                                 "state": "not_sent", "delivery_id": delivery_id,
                                 "detail": "首次登记失败，未调用宿主；不得视为重复成功"})
                return
            if outcome.get("status") in ("pending", "absent"):
                self._send(200, {"delivery_id": delivery_id, "state": "unknown",
                                 "detail": "delivery_pending_unsettled",
                                 "host_status": "unknown"})
                return
            record = outcome.get("record") or record
            current_state = str(record.get("state") or "")
        if current_state == "not_sent":
            self._send(409, {"error": "delivery_not_sent", "state": "not_sent",
                             "delivery_id": delivery_id,
                             "detail": str(record.get("detail") or
                                           "登记后未调用宿主，未投递")})
            return
        trace: list[str] = []
        try:
            readback_state, evidence = self._host_readback(record, trace)
        except StateRegistryError as error:
            self._send(503, {"error": error.reason, "state": "not_sent",
                             "delivery_id": delivery_id})
            return
        if readback_state != current_state:
            record["state"] = readback_state
            record["host_status"] = readback_state
            record["readback_at"] = now_iso()
            record["readback_evidence"] = evidence
            registry_error = self._persist(record)
            if registry_error:
                self._send(503, {"error": registry_error, "state": "unknown",
                                 "delivery_id": delivery_id})
                return
        payload = self._response_payload(record, readback_state, evidence)
        payload["callOrder"] = trace
        self._send(200, payload)

    def _deliver(self) -> None:
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        if not self._transport_gate():
            return
        if not self._state_gate():
            return
        if not self._delivery_gate():
            return
        envelope = self._body()
        if envelope is None:
            self._send(400, {"error": "bad_json"})
            return
        delivery_id = str(envelope.get("delivery_id") or "")
        task_id = str(envelope.get("task_id") or "")
        attempt_no = str(envelope.get("attempt_no") or "")
        if not delivery_id or not task_id or not attempt_no:
            self._send(400, {"error": "missing_delivery_identity"})
            return
        request_sha = self._request_sha(envelope)
        target_ok = self._target_matches(envelope)
        binding_state = self._binding_gate()
        if binding_state is not None:
            self._send(409, {"error": "binding_invalid", "binding": binding_state,
                             "capability": binding_state.get("capability", "BLOCKED")})
            return
        try:
            existing = self.state.get(delivery_id)
        except StateRegistryError as error:
            self._send(503, {"error": error.reason, "state": "not_sent",
                             "delivery_id": delivery_id})
            return
        if existing is not None:
            self._replay(existing, target_ok, request_sha)
            return
        if not target_ok:
            self._send(403, {"error": "target_mismatch"})
            return
        title = str(envelope.get("task_title") or envelope.get("title") or "")
        if envelope.get("kind") == "message":
            text = (f"【三原协作桥接】delivery_id={delivery_id}\n"
                    f"来自 {envelope.get('from_role', '')} 的消息：\n{envelope.get('body', '')}\n"
                    "请在原会话中处理；不要重复派发。")
        else:
            text = (f"【三原协作桥接任务】\n"
                    f"delivery_id={delivery_id}\ntask_id={task_id}\nattempt={attempt_no}\n"
                    f"标题：{title}\n任务角色：{envelope.get('task_role', '')}\n"
                    f"准写范围：{envelope.get('write_scope', '')}\n"
                    f"任务范围：{envelope.get('scope', '')}\n"
                    "请在本会话中执行并交回；不要新建会话或重复派发。")
        metadata = {"trisession": {"delivery_id": delivery_id, "task_id": task_id,
                                   "attempt": attempt_no,
                                   "kind": envelope.get("kind", "dispatch")}}
        record = {
            "receipt_id": "KIMI-" + hashlib.sha256(delivery_id.encode()).hexdigest()[:16],
            "delivery_id": delivery_id, "host": self.config["host"],
            "session_id": self.client.session_id, "account": self.config["account"],
            "workspace": self.config["workspace"], "observed_at": now_iso(),
            "prompt_id": "", "native_prompt_id": "", "message_id": "",
            "state": "pending", "request_sha256": request_sha,
            "dispatch_id": str(envelope.get("dispatch_id") or ""),
            "task_id": task_id, "attempt_no": attempt_no,
            "evidence": {"kimi_code": self.config["host_version"],
                         "kimi_server": self.config.get("server_version", ""),
                         "source": "kimi-desktop-embedded-api", "prompt_status": ""},
        }
        begun = self.state.begin(delivery_id, record)
        if begun.get("status") == "failed":
            self._send(503, {"error": begun.get("error") or "registration_failed",
                             "state": "not_sent", "delivery_id": delivery_id,
                             "detail": begun.get("detail") or
                                       "首次登记失败；未调用宿主"})
            return
        if begun.get("status") == "existing":
            self._replay(begun.get("record") or record, target_ok, request_sha)
            return
        # 登记已可靠落盘，之后才允许调用宿主。
        trace: list[str] = []
        try:
            with self.binding.host_call(trace):
                status, body = self.client.prompt(text, delivery_id, metadata)
        except BindingBlocked as error:
            record.update(state="not_sent", detail="binding_invalid_before_upstream",
                          readback_at=now_iso())
            registry_error = self._persist(record)
            self._send(409, {"error": "binding_invalid", "binding": error.result,
                             "delivery_id": delivery_id, "state": "not_sent",
                             "registryError": registry_error})
            return
        except ReceiverUnverified as error:
            record.update(state="not_sent",
                          detail="connection_receiver_unverified_before_upstream",
                          readback_at=now_iso())
            registry_error = self._persist(record)
            self._send(409, {"error": "connection_receiver_unverified",
                             "capability": "BLOCKED",
                             "delivery_id": delivery_id, "state": "not_sent",
                             "evidence": error.proof,
                             "registryError": registry_error})
            return
        if status != 200 or not isinstance(body, dict) or body.get("code") != 0:
            # 宿主可能已受理；响应未知不得自动补发，保留原 ID 等待按原生身份读回。
            record.update(state="unknown", detail="upstream_rejected_or_unknown",
                          readback_at=now_iso(),
                          evidence={**record.get("evidence", {}),
                                    "upstream_status": status,
                                    "upstream_code": body.get("code")
                                    if isinstance(body, dict) else None})
            registry_error = self._persist(record)
            payload = {"error": "kimi_prompt_unknown", "status": status,
                       "state": "unknown", "delivery_id": delivery_id,
                       "detail": "宿主未给出可确认的成功回执；未自动补发"}
            if registry_error:
                payload["registryError"] = registry_error
            transport_unknown = status == 503 and body.get("code") == 503
            self._send(200 if transport_unknown else 502, payload)
            return
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        response_prompt_id = str(data.get("prompt_id") or "")
        message_id = str(data.get("user_message_id") or data.get("message_id") or "")
        prompt_status = str(data.get("status") or data.get("state") or "")
        record["evidence"] = {**record.get("evidence", {}),
                              "prompt_status": prompt_status,
                              "upstream_prompt_id": response_prompt_id}
        readback_state = "unknown"
        readback_evidence: dict[str, Any] = {}
        if not response_prompt_id:
            record["detail"] = "native_prompt_id_missing_in_upstream_response"
        elif response_prompt_id == delivery_id:
            # 本地 delivery_id 不能冒充原生 prompt_id。
            record["detail"] = "native_prompt_id_is_local_alias"
        else:
            record["native_prompt_id"] = response_prompt_id
            record["prompt_id"] = response_prompt_id
            record["message_id"] = message_id
            try:
                readback_state, readback_evidence = self._host_readback(record, trace)
            except StateRegistryError as error:
                self._send(503, {"error": error.reason, "state": "unknown",
                                 "delivery_id": delivery_id})
                return
            except (BindingBlocked, ReceiverUnverified):
                readback_state = "unknown"
                readback_evidence = {"reason": "readback_binding_invalid"}
            if readback_state == "unknown":
                # 原生读回无法确认时，只允许明确 queued 的宿主状态；其余保持 unknown。
                state_text = prompt_status.lower()
                if state_text in ("queued", "pending"):
                    readback_state = "queued"
                    readback_evidence = {"reason": "host_reports_queued",
                                         "hostState": prompt_status,
                                         "readback": readback_evidence}
                elif state_text == "accepted":
                    readback_evidence = {
                        "reason": "host_accepted_without_native_identity",
                        "hostState": prompt_status, "readback": readback_evidence}
                else:
                    readback_evidence = {"reason": "native_prompt_unconfirmed",
                                         "hostState": prompt_status,
                                         "readback": readback_evidence}
        record["state"] = readback_state
        record["host_status"] = readback_state
        record["readback_at"] = now_iso()
        record["readback_evidence"] = readback_evidence
        registry_error = self._persist(record)
        payload = self._response_payload(record, readback_state, readback_evidence)
        payload["callOrder"] = trace
        if registry_error:
            payload["registryError"] = registry_error
            self._send(503, {**payload, "state": "unknown",
                             "error": registry_error})
            return
        self._send(200, payload)

    # ---- 停写 ----------------------------------------------------------
    def _stop(self) -> None:
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        if not self._transport_gate():
            return
        if not self._state_gate():
            return
        if not self._delivery_gate():
            return
        body = self._body()
        if body is None:
            self._send(400, {"error": "bad_json"})
            return
        task_id = str(body.get("task_id") or "")
        attempt = str(body.get("attempt_no") or "")
        dispatch_id = str(body.get("dispatch_id") or "")
        if not task_id or not attempt:
            self._send(400, {"error": "missing_delivery_identity"})
            return
        binding_state = self._binding_gate()
        if binding_state is not None:
            self._send(409, {"error": "binding_invalid", "binding": binding_state,
                             "state": "unconfirmed",
                             "capability": binding_state.get("capability", "BLOCKED")})
            return
        try:
            records = self.state.deliveries_snapshot()
        except StateRegistryError as error:
            self._send(503, {"error": error.reason, "state": "not_sent",
                             "detail": "账本不可读；停写无法核对"})
            return
        candidates = [value for value in records
                      if str(value.get("task_id", "")) == task_id
                      and str(value.get("attempt_no", "")) == attempt]
        if dispatch_id:
            candidates = [value for value in candidates
                          if str(value.get("dispatch_id") or "") == dispatch_id]
        try:
            current_attempt = int(attempt)
        except ValueError:
            current_attempt = -1
        if current_attempt >= 0:
            later_attempts = [value for value in records
                              if str(value.get("task_id", "")) == task_id
                              and str(value.get("attempt_no", "")).isdigit()
                              and int(value.get("attempt_no")) > current_attempt]
            if later_attempts:
                self._send(409, {"state": "unconfirmed",
                                 "detail": "新尝试已接替，旧尝试取消请求不得确认",
                                 "evidence": {"requestedAt": now_iso(),
                                              "laterAttempts": len(later_attempts),
                                              "source": "kimi-desktop-embedded-api"}})
                return
        if not candidates:
            self._send(404, {"state": "unconfirmed",
                             "detail": "没有与当前任务/尝试/派工匹配的唯一投递；未发出取消"})
            return
        if len(candidates) != 1:
            self._send(409, {"state": "unconfirmed",
                             "detail": "同一任务/尝试存在多个原生提示且目标不唯一；未发出取消",
                             "evidence": {"requestedAt": now_iso(),
                                          "candidateCount": len(candidates),
                                          "source": "kimi-desktop-embedded-api"}})
            return
        record = candidates[0]
        if (record.get("host") != self.config["host"]
                or record.get("session_id") != self.client.session_id
                or record.get("account") != self.config["account"]
                or record.get("workspace") != self.config["workspace"]):
            self._send(403, {"state": "unconfirmed", "error": "target_mismatch"})
            return
        native_prompt_id = str(record.get("native_prompt_id") or "")
        if not native_prompt_id or native_prompt_id == record.get("delivery_id"):
            self._send(409, {"state": "unconfirmed",
                             "detail": "投递没有可精确取消的原生提示 ID；"
                                       "禁止用本地 delivery_id 冒充"})
            return
        requested_at = now_iso()
        try:
            with self.binding.host_call():
                status, resp = self.client.abort(native_prompt_id)
        except BindingBlocked as error:
            self._send(409, {"state": "unconfirmed", "error": "binding_invalid",
                             "detail": "取消前绑定核对失败；未发出取消",
                             "binding": error.result,
                             "evidence": {"requestedAt": requested_at}})
            return
        except ReceiverUnverified as error:
            self._send(409, {"state": "unconfirmed",
                             "error": "connection_receiver_unverified",
                             "capability": "BLOCKED",
                             "detail": "取消前无法证明凭据连接接收方；未发出取消",
                             "evidence": {"requestedAt": requested_at,
                                          "proof": error.proof}})
            return
        response_data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        abort_ok = (status == 200 and resp.get("code") == 0
                    and response_data.get("aborted") is True)
        if not abort_ok:
            self._send(200, {"state": "unconfirmed",
                             "detail": "原生取消未确认、aborted 非 true 或返回未找到",
                             "evidence": {"requestedAt": requested_at,
                                          "promptId": native_prompt_id,
                                          "attemptNo": attempt,
                                          "abortStatus": status,
                                          "abortCode": resp.get("code"),
                                          "aborted": response_data.get("aborted"),
                                          "source": "kimi-desktop-embedded-api"}})
            return
        confirmed = False
        rounds: list[dict[str, Any]] = []
        failure_reason = ""
        for round_index in range(1, STOP_MAX_ROUNDS + 1):
            local = self.binding.enforce_for_use()
            if not local.get("ok"):
                failure_reason = "binding_invalid_during_stop"
                break
            started_at = now_iso()
            try:
                with self.binding.host_call():
                    session_status, session_body = self.client.session()
            except BindingBlocked as error:
                rounds.append({"round": round_index,
                               "readbackStartedAt": started_at,
                               "reasons": ["binding_invalid_during_stop"],
                               "binding": error.result})
                failure_reason = "binding_invalid_during_stop"
                break
            except ReceiverUnverified as error:
                rounds.append({"round": round_index,
                               "readbackStartedAt": started_at,
                               "reasons": ["connection_receiver_unverified"],
                               "proof": error.proof})
                failure_reason = "connection_receiver_unverified"
                break
            observed_at = now_iso()
            if (session_status != 200 or not isinstance(session_body, dict)
                    or session_body.get("code") != 0):
                evaluation = {"ok": False, "reasons": ["session_readback_unavailable"],
                              "evidence": {"round": round_index,
                                           "readbackStartedAt": started_at,
                                           "readbackObservedAt": observed_at,
                                           "sessionStatus": session_status}}
            else:
                evaluation = evaluate_stop_readback(
                    session_body.get("data"), attempt, started_at, observed_at)
            evaluation["evidence"] = {"round": round_index,
                                      "readbackStartedAt": started_at,
                                      "readbackObservedAt": observed_at,
                                      **evaluation.get("evidence", {})}
            evidence = evaluation["evidence"]
            if self.client.last_proof is not None:
                evidence["receiverProof"] = self.client.last_proof
            rounds.append(evaluation)
            if evaluation["ok"]:
                confirmed = True
                break
            failure_reason = ",".join(evaluation["reasons"])
            time.sleep(STOP_POLL_INTERVAL)
        last_round = rounds[-1] if rounds else {}
        evidence_payload = {
            "requestedAt": requested_at, "observedAt": now_iso(),
            "promptId": native_prompt_id, "attemptNo": attempt,
            "abortStatus": status, "abortCode": resp.get("code"),
            "abortResponse": response_data,
            "roundCount": len(rounds), "rounds": rounds,
            "lastRound": last_round,
            "readbackLaterThanLastSubtaskStop": bool(
                (last_round.get("evidence") or {}).get(
                    "readbackLaterThanLastSubtaskStop")),
            "source": "kimi-desktop-embedded-api",
        }
        if confirmed:
            detail = "Kimi 当前轮次、队列、子任务和待写证据已明确停止"
        elif failure_reason:
            detail = f"停写证据不完整（{failure_reason}）；保持 unconfirmed"
        else:
            detail = "缺少明确队列/运行状态读回，不能确认停写"
        self._send(200, {"state": "confirmed" if confirmed else "unconfirmed",
                         "detail": detail, "evidence": evidence_payload})


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def build_transport(config: dict[str, Any],
                    environ: dict[str, str] | None = None) -> ReceiverProver:
    env = os.environ if environ is None else environ
    policy = validate_runtime_config(config, env)
    if policy["synthetic_transport"]:
        return SyntheticTransportProver(
            policy=lambda: synthetic_transport_authorized(config, env))
    return WindowsTcpReceiverProver()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    host = str(config.get("host") or "kimi-desktop")
    session_id = str(config.get("session_id") or "")
    bridge_token_path = str(config.get("bridge_token_file")
                            or config.get("token_file") or "")
    kimi_token_path = str(config.get("kimi_token_file") or "")
    base_url = str(config.get("kimi_base_url") or "http://127.0.0.1:53282")
    port = int(config.get("port") or 39012)
    fields = {"host": host, "account": str(config.get("account") or ""),
              "workspace": str(config.get("workspace") or ""),
              "session_id": session_id,
              "host_version": str(config.get("host_version") or "1.3.7"),
              "server_version": str(config.get("server_version") or "2.6.2"),
              "settle_timeout": config.get("settle_timeout") or DEFAULT_SETTLE_TIMEOUT}
    for key, value in fields.items():
        if not value:
            print(f"missing config field: {key}", file=sys.stderr)
            return 2
    parsed = urlparse(base_url)
    if parsed.scheme != "http" or parsed.hostname not in LOOPBACK:
        print("kimi_base_url must be loopback http", file=sys.stderr)
        return 2
    try:
        policy = validate_runtime_config(config, os.environ)
    except ConfigError as error:
        print(f"{error.reason}: {error.detail}", file=sys.stderr)
        return 2
    state = BridgeState(Path(config.get("state_file") or "state/kimi-hostbridge.json"))
    if not state.readable:
        print(f"state_registry_unreadable: {state.error}"
              "（已有账本损坏/不可读；不以空账本启动）", file=sys.stderr)
        return 3
    bridge_token = read_token(bridge_token_path)
    kimi_token = read_token(kimi_token_path)
    if not bridge_token or not kimi_token:
        print("empty token", file=sys.stderr)
        return 2
    transport = build_transport(config, os.environ)
    client = KimiClient(base_url, kimi_token, session_id, prover=transport)
    binding_config = {"host": host, "account": config.get("account"),
                      "workspace": config.get("workspace"),
                      "session_id": session_id,
                      "host_version": fields["host_version"],
                      "server_version": fields["server_version"],
                      "kimi_base_url": base_url,
                      "binding_mode": policy["mode"],
                      "synthetic_transport": policy["synthetic_transport"],
                      "authorization": config.get("authorization") or {}}
    Handler.config = fields
    Handler.token = bridge_token
    Handler.state = state
    Handler.client = client
    Handler.binding = Binding(binding_config, client, state)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    print(f"kimi host bridge listening on http://127.0.0.1:{port}"
          f" (mode={policy['mode']}, transport={transport.kind})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
