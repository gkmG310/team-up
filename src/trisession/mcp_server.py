"""三原试点 MCP Server（Kimi Work 个人插件 / 通用 MCP 客户端）。

工具（仅三类）：
- trisession_list_tasks   查询有权领取/已领取的指定任务及状态
- trisession_claim_task   服务端原子领单（绑定 endpoint/task/attempt/工作区）
- trisession_submit_result 提交结构化结果并返回可读回回执

接入身份由服务端注册文件（config/mcp/<endpoint>.json）决定，工具参数不接受
session_id/工作区自报；stdio 由插件进程启动，HTTP 仅回环并校验 Origin。
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from urllib.parse import urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .adapters import build_registry
from .core import DomainError, Service

PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-03-26")
SERVER_INFO = {"name": "trisession-mcp", "version": "0.3.0"}
_SESSIONS: dict[str, dict[str, Any]] = {}
_SESSIONS_LOCK = threading.Lock()
SESSION_TTL_SECONDS = 3600
TOOLS_MANIFEST = Path(__file__).resolve().parents[2] / "mcp" / "tools.json"


def load_tools_manifest(path: Path | None = None) -> list[dict[str, Any]]:
    manifest_path = Path(os.environ.get("TRISESSION_MCP_MANIFEST") or path or TOOLS_MANIFEST)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    tools = data.get("tools") if isinstance(data, dict) else None
    if not isinstance(tools, list) or not tools:
        raise RuntimeError("MCP 工具清单为空")
    names = [str(item.get("name") or "") for item in tools if isinstance(item, dict)]
    if len(names) != len(tools) or len(names) != len(set(names)) or not all(names):
        raise RuntimeError("MCP 工具清单名称非法或重复")
    return tools


TOOLS = load_tools_manifest()
TOOL_NAMES = {tool["name"] for tool in TOOLS}


class EndpointError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def load_endpoint(config_dir: Path, endpoint_id: str, *,
                  require_session_id: bool = False) -> dict[str, Any]:
    path = Path(config_dir) / "mcp" / f"{endpoint_id}.json"
    if not path.is_file():
        raise EndpointError("endpoint_unknown", f"接入端注册不存在：{path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ("endpointId", "sessionKey", "host", "workspace"):
        if not str(data.get(key) or "").strip():
            raise EndpointError("endpoint_invalid", f"接入端注册缺少 {key}")
    if str(data["endpointId"]) != endpoint_id:
        raise EndpointError("endpoint_mismatch", "接入端 ID 与文件名不一致")
    session_id = data.get("sessionId")
    if require_session_id and (not isinstance(session_id, str) or not session_id.strip()):
        raise EndpointError("endpoint_session_missing", "真实接入端必须固定指定旧会话的 sessionId")
    token_sha = str(data.get("tokenSha256") or "")
    if token_sha:
        token_file = Path(config_dir) / str(data.get("tokenFile") or f"mcp/{endpoint_id}.token")
        try:
            import hashlib

            actual = hashlib.sha256(token_file.read_text(encoding="utf-8").strip().encode()).hexdigest()
        except OSError:
            raise EndpointError("endpoint_token_missing", "接入端令牌文件不可读")
        if actual != token_sha:
            raise EndpointError("endpoint_token_mismatch", "接入端令牌哈希不匹配")
    data["_configDir"] = str(config_dir)
    return data


class ToolServer:
    def __init__(self, root: Path, config_dir: Path, endpoint_id: str,
                 source: str = "synthetic", mode: str = "synthetic", *,
                 expected_session_id: str = "", expected_workspace: str = "",
                 proof_db: Path | None = None, expected_conv_digest: str = "",
                 coordinator_pipe: str = "", _coordinator_service: Service | None = None,
                 _caller_token: Any = None, _kimiwork_runtime: Any = None,
                 _codex_worker_internal: bool = False, _zcode_worker_internal: bool = False):
        if source not in ("synthetic", "real"):
            raise EndpointError("bad_source", "来源只能是 synthetic/real")
        if mode not in ("synthetic", "native"):
            raise EndpointError("bad_mode", "适配器模式只能是 synthetic/native")
        if source == "real" and mode == "synthetic":
            raise EndpointError("bad_source_mode", "真实来源不能配 synthetic 适配器")
        isolated_manual = (endpoint_id in ("kimiwork", "kimicode", "antigravity") and _coordinator_service is not None
                           and _kimiwork_runtime is not None
                           and _coordinator_service._manual_runtime_for(endpoint_id) is _kimiwork_runtime)
        self._protected_manual = isolated_manual
        if source == "real" and not isolated_manual and os.environ.get("TRISESSION_ALLOW_REAL_DELIVERY") != "1":
            raise EndpointError("real_delivery_blocked",
                                "真实来源/MCP 写入默认关闭；需显式开启真实投递开关")
        if (source == "real" and endpoint_id == "opencode" and (_coordinator_service is None or not _coordinator_service._opencode_enabled())):
            raise EndpointError("host_dispatch_unavailable",
                                "OpenCode native dispatch and readback are not connected")
        cleaned_digest = str(expected_conv_digest or "").strip().lower()
        if bool(proof_db) != bool(cleaned_digest):
            raise EndpointError("proof_config_incomplete",
                                "逐调用证明准入需同时指定非空 proof_db 与 expected_conv_digest")
        self.config_dir = Path(config_dir)
        self.endpoint_id = str(endpoint_id or "").strip()
        self.expected_session_id = str(expected_session_id or "")
        self.expected_workspace = str(expected_workspace or "")
        self.proof_db = Path(proof_db) if proof_db else None
        self.expected_conv_digest = cleaned_digest
        self.expected_connection_id = (
            "" if _coordinator_service is not None else os.environ.get("TRISESSION_CONNECTION_ID", "").strip()
        )
        self._caller_token = _caller_token
        self.endpoint = load_endpoint(config_dir, endpoint_id, require_session_id=source == "real")

        if expected_session_id or expected_workspace:
            if not expected_session_id or not expected_workspace:
                raise EndpointError("endpoint_identity_required",
                                    "OpenCode requires a verified session and workspace")
            if (self.endpoint.get("sessionId") != expected_session_id
                    or self.endpoint.get("workspace") != expected_workspace):
                raise EndpointError("endpoint_identity_mismatch",
                                    "Host session or workspace does not match the MCP registration")
        self.observer_log = os.environ.get("TRISESSION_OBSERVER_LOG", "")
        self.run_id = os.environ.get("TRISESSION_RUN_ID", "")
        self._observer_lock = threading.Lock()
        self._observer_seq = 0
        self._is_coordinator_internal = _coordinator_service is not None
        self.coordinator_pipe = "" if self._is_coordinator_internal else str(coordinator_pipe or "").strip()
        self._expected_server_sid = ""
        self._expected_server_mode = "token_user"
        self._pipe_timeout_sec = 10.0
        production = source == "real" and bool(getattr(_coordinator_service, "_production_mode", False))
        if source == "real" and not self._is_coordinator_internal:
            from .admin_auth import load_coordinator_client

            client = load_coordinator_client(config_dir, self.coordinator_pipe)
            if client is None and self.coordinator_pipe:
                raise EndpointError("coordinator_client_unverified", "缺少可信协调器连接描述或管道不匹配")
            if client is not None:
                self.coordinator_pipe = client["coordinator_pipe"]
                self._expected_server_sid = client["service_sid"]
                self._expected_server_mode = client["service_sid_mode"]
                self._pipe_timeout_sec = client["pipe_io_timeout_sec"]
                production = client["deployment_id"].startswith("DEP-SIX-PROD-")
        if self._is_coordinator_internal:
            self.service = _coordinator_service  # type: ignore[assignment]
        elif source == "real":
            real_db = Path(root) / "real" / "hub.sqlite3"
            if not self.coordinator_pipe and not real_db.is_file():
                raise EndpointError(
                    "real_single_writer_required",
                    "真实模式 MCP 禁止直接初始化临时真实账本，必须由协调器唯一写入进程创建并通过 coordinator_pipe 转发",
                )
            # 真实外部客户端仅转发，不打开本地真实账本。
            self.service = None
        else:
            self.service = Service(root, build_registry(root / source, config_dir, mode=mode),
                                   source=source)
        self.source = source
        self.tools = TOOLS
        if production:
            from .orchestration_primitives import scoped_tools

            permitted = scoped_tools(self.endpoint_id, TOOL_NAMES)
            if _coordinator_service is not None and (
                    (_codex_worker_internal and self.endpoint_id == "codex"
                     and "codex" in getattr(_coordinator_service, "_headless_runner_roles", ()))
                    or (_zcode_worker_internal and self.endpoint_id == "zcode"
                        and _coordinator_service._zcode_registered())):
                permitted = ("trisession_claim_task", "trisession_submit_result")
            self.tools = [tool for tool in TOOLS if tool["name"] in permitted]
        self._tool_names = {tool["name"] for tool in self.tools}

    def observe(self, method: str, tool: str = "") -> None:
        """Append an entry before business authorization; synthetic evidence only."""
        if not self.observer_log:
            return
        with self._observer_lock:
            self._observer_seq += 1
            row = {"seq": self._observer_seq, "method": method, "tool": tool,
                   "endpoint": self.endpoint.get("endpointId", ""),
                   "runId": self.run_id, "pid": os.getpid()}
            path = Path(self.observer_log)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _error(self, code: str, message: str) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": message}], "isError": True,
                "_meta": {"errorCode": code}}

    def _check_schema(self, name: str, arguments: Any) -> dict[str, Any]:
        if not isinstance(arguments, dict):
            raise EndpointError("schema_violation", "arguments 必须是对象")
        tool = next((item for item in TOOLS if item["name"] == name), None)
        if tool is None:
            raise EndpointError("tool_unknown", f"未知工具：{name}")
        schema = tool["inputSchema"]
        props = schema.get("properties") or {}
        extra = sorted(set(arguments) - set(props))
        if extra:
            raise EndpointError("schema_violation", f"不接受的字段：{','.join(extra)}")
        for key in schema.get("required") or []:
            if key not in arguments:
                raise EndpointError("schema_violation", f"缺少必填字段：{key}")
        def check(value: Any, schema: dict[str, Any], path: str) -> None:
            if "anyOf" in schema and isinstance(value, (dict, list)):
                raise EndpointError("schema_violation", f"{path} 必须是标量")
            expected = schema.get("type")
            if expected == "string" and not isinstance(value, str):
                raise EndpointError("schema_violation", f"{path} 必须是字符串")
            if expected == "string" and path.endswith("sha256"):
                import re as _re
                if not isinstance(value, str) or not _re.fullmatch(r"[0-9a-fA-F]{64}", value):
                    raise EndpointError("schema_violation", f"{path} 必须是非空 64 位十六进制")
            if expected == "integer":
                if isinstance(value, bool) or not isinstance(value, int):
                    raise EndpointError("schema_violation", f"{path} 必须是整数")
                if "minimum" in schema and value < int(schema["minimum"]):
                    raise EndpointError("schema_violation",
                                        f"{path} 必须不小于 {schema['minimum']}")
            if expected == "array":
                if not isinstance(value, list):
                    raise EndpointError("schema_violation", f"{path} 必须是数组")
                item_schema = schema.get("items") or {}
                for index, item in enumerate(value):
                    check(item, item_schema, f"{path}[{index}]")
            if expected == "scalar":
                if isinstance(value, (dict, list)):
                    raise EndpointError("schema_violation", f"{path} 必须是标量")
            if expected == "boolean" and not isinstance(value, bool):
                raise EndpointError("schema_violation", f"{path} 必须是布尔值")
            if expected == "object":
                if not isinstance(value, dict):
                    raise EndpointError("schema_violation", f"{path} 必须是对象")
                if schema.get("additionalProperties") is False:
                    extra = set(value) - set(schema.get("properties") or {})
                    if extra:
                        raise EndpointError("schema_violation",
                                            f"{path} 不接受字段：{','.join(sorted(extra))}")
                for child, child_schema in (schema.get("properties") or {}).items():
                    if child in value:
                        check(value[child], child_schema, f"{path}.{child}")

        for key, value in arguments.items():
            check(value, props.get(key) or {}, key)
        return arguments

    def _check_roots(self, arguments: dict[str, Any]) -> None:
        roots = [Path(item) for item in self.endpoint.get("roots") or []]
        task_id = str(arguments.get("taskId") or "")
        if task_id:
            branch = self.service._mcp_branch(task_id, self.endpoint)
            number = int(branch["current_attempt"] or 0)
            attempt = self.service.attempt(task_id, branch["role"], number) if number else {}
            if attempt.get("worktree_json"):
                roots = [Path(attempt["target_workspace"])]
        if not roots:
            raise EndpointError("roots_missing",
                                "接入端未登记工件/证据授权根，拒绝提交路径")
        roots = [Path(item).resolve() for item in roots]
        def check_path(value: Any, where: str) -> None:
            if not isinstance(value, str) or not value:
                raise EndpointError("schema_violation", f"{where} 必须含 path")
            candidate = Path(value)
            if not candidate.is_absolute():
                raise EndpointError("path_relative", "MCP 提交路径必须为绝对路径")
            resolved = candidate.resolve()
            if not any(resolved == root or root in resolved.parents for root in roots):
                raise EndpointError("path_forbidden", "路径不在接入端授权根内")

        for section in ("artifacts", "evidence"):
            for item in arguments.get(section) or []:
                if not isinstance(item, dict):
                    raise EndpointError("schema_violation", f"{section} 每项必须是对象")
                check_path(item.get("path"), section)
        for assertion in arguments.get("assertions") or []:
            if not isinstance(assertion, dict):
                raise EndpointError("schema_violation", "assertions 每项必须是对象")
            for ev in assertion.get("evidence") or []:
                if not isinstance(ev, dict):
                    raise EndpointError("schema_violation", "嵌套断言证据必须是对象")
                check_path(ev.get("path"), "assertions[].evidence")

    def _verify_trusted_connection(
        self,
        conn: sqlite3.Connection,
        *,
        eff_conn: str,
        expected_gen: str,
        now: float,
        connection_proof: str = "",
        attached: bool = False,
    ) -> None:
        """真实模式要求可信宿主登记与会话凭证，并在业务提交时重新核对。"""
        db = "call_proofs" if attached else "main"
        has_tbl = conn.execute(
            f"SELECT name FROM {db}.sqlite_master WHERE type='table' AND name='trusted_connections'"
        ).fetchone()
        require_tc = self.source == "real" or bool(self.endpoint.get("requireTrustedConnection"))
        if not has_tbl:
            if require_tc:
                raise EndpointError("mcp_connection_untrusted", "端点要求受信连接表但证明库未登记 trusted_connections")
            return
        if not eff_conn:
            raise EndpointError("mcp_connection_untrusted", "缺少受信连接标识（connection_id）")
        if eff_conn.startswith("headless-") and not getattr(self, "_protected_headless", False):
            raise EndpointError("mcp_connection_untrusted", "无头托管连接仅限协调器内部使用")
        real = self.source == "real"
        if real:
            cols = {r[1] for r in conn.execute(f"PRAGMA {db}.table_info(trusted_connections)")}
            if "credential_sha256" not in cols:
                raise EndpointError("mcp_connection_untrusted", "真实模式受信连接表缺少凭证摘要")
            if not isinstance(connection_proof, str) or not re.fullmatch(r"[0-9a-f]{64}", connection_proof):
                raise EndpointError("mcp_connection_untrusted", "缺少宿主提供的连接证明")
        secret_column = ", credential_sha256" if real else ""
        row = conn.execute(
            "SELECT endpoint_id, conv_digest, client_sid, binding_generation, revoked_at, expires_at"
            f"{secret_column} FROM {db}.trusted_connections WHERE connection_id = ?",
            (eff_conn,),
        ).fetchone()
        if not row:
            raise EndpointError("mcp_connection_untrusted", "连接标识不在受保护受信连接登记表中")
        tc_ep, tc_conv, tc_sid, tc_gen, tc_rev, tc_exp = (
            str(row[0] or "").strip(),
            str(row[1] or "").strip().lower(),
            str(row[2] or "").strip(),
            str(row[3] or "").strip(),
            str(row[4] or "").strip(),
            row[5],
        )
        if real:
            actual_digest = hashlib.sha256(connection_proof.encode("ascii")).hexdigest()
            if not hmac.compare_digest(actual_digest, str(row[6] or "")):
                raise EndpointError("mcp_connection_untrusted", "宿主连接证明与登记不符")
            if not tc_sid or tc_exp is None or not str(tc_exp).strip():
                raise EndpointError("mcp_connection_untrusted", "真实模式受信连接缺少客户端 SID 或有效期限")
        if tc_rev:
            raise EndpointError("mcp_connection_untrusted", "受信连接已撤销，拒绝继续准入")
        if tc_exp is not None and str(tc_exp).strip() != "":
            try:
                expires_at = float(tc_exp)
            except (TypeError, ValueError, OverflowError):
                raise EndpointError("mcp_connection_untrusted", "受信连接过期时间无效") from None
            if not math.isfinite(expires_at):
                raise EndpointError("mcp_connection_untrusted", "受信连接过期时间无效")
            if expires_at <= now:
                raise EndpointError("mcp_connection_untrusted", "受信连接已过期，拒绝继续准入")
        if tc_ep != self.endpoint_id:
            raise EndpointError("mcp_connection_untrusted", "受信连接归属端点与当前请求端点不符")
        if self.source == "real" and not tc_conv:
            raise EndpointError("mcp_connection_untrusted", "真实模式受信连接缺少原会话摘要")
        if tc_conv and tc_conv != self.expected_conv_digest:
            raise EndpointError("mcp_connection_untrusted", "受信连接原会话摘要与当前端点不符")
        caller_sid = str(getattr(self._caller_token, "user_sid", "") or "").strip() if self._caller_token is not None else ""
        if tc_sid and (not caller_sid or tc_sid != caller_sid):
            raise EndpointError("mcp_connection_untrusted", "受信连接绑定的客户端 Windows SID 缺失或与管道模拟身份不符")
        if self.source == "real" and not tc_gen:
            raise EndpointError("mcp_connection_untrusted", "真实模式受信连接缺少绑定代次")
        if tc_gen and expected_gen and tc_gen != expected_gen:
            raise EndpointError("mcp_connection_untrusted", "受信连接绑定代次与当前绑定代次不符")

    def _prepare_per_call_proof(self, name: str, arguments: dict[str, Any],
                                *, connection_id: str = "",
                                connection_proof: str = "",
                                proof_nonce: str = "", approval_request_id: str = "") -> tuple[str, Any, dict[str, Any]]:
        """前置核验逐调用证明与受信连接，但不提前置 used=1；返回延迟到业务提交事务内执行的原子消费回调。"""
        binding = self.service.binding(str(self.endpoint.get("sessionKey") or "")) or {}
        live_gen = str(binding.get("generation") or "").strip()
        if not self.proof_db:
            if self.source == "real":
                raise EndpointError("real_proof_required", "真实来源禁止无证明调用")
            return live_gen, None, {"consumed": True}
        conn_arg = str(connection_id or "").strip()
        if conn_arg and self.expected_connection_id and conn_arg != self.expected_connection_id:
            raise EndpointError("proof_denied", "请求连接标识与服务端固定连接标识不一致")
        eff_conn = (conn_arg or self.expected_connection_id or "").strip()
        if self.source == "real" and not eff_conn:
            raise EndpointError("proof_connection_required",
                                "真实来源缺少可信连接标识（Mcp-Session-Id 或 TRISESSION_CONNECTION_ID）")
        if not self.proof_db.is_file():
            raise EndpointError("proof_denied", "缺少逐调用证明存储")
        if not binding or str(binding.get("revoked_at") or "").strip():
            raise EndpointError("proof_denied", "目标会话绑定缺失或已撤销，旧证明已永久失效")
        from .core import parse_timestamp
        from datetime import datetime, timezone
        exp = parse_timestamp(str(binding.get("valid_until") or ""))
        if exp is not None and datetime.now(timezone.utc) > exp:
            raise EndpointError("proof_denied", "目标会话绑定已过期，拒绝准入")
        if self.source == "real" and binding.get("transport") != "self" and str(binding.get("verified") or "") != "1":
            raise EndpointError("proof_denied", "目标会话绑定未核验，拒绝准入")
        from .core import digest

        args_sha = digest(arguments)
        queue = self.service._approval_queue if self.source == "real" else None
        intent = None
        if queue is not None:
            from .approval import permitted_tool

            permitted_tool(name, arguments)
            intent = queue.require_proof(approval_request_id, proof_nonce, eff_conn, name, args_sha, self)
        req_task = str(arguments.get("taskId") or "").strip()
        if self.source == "real" and name == "trisession_read_inbox" and not req_task:
            raise EndpointError("bad_arguments", "真实模式读取收件箱必须指定 taskId")
        session_key = str(self.endpoint.get("sessionKey") or "")
        ep_gen = str(self.endpoint.get("bindingGeneration") or "").strip()
        if ep_gen and live_gen and ep_gen != live_gen:
            raise EndpointError("proof_denied", "接入端登记代次与账本当前绑定代次不一致")
        expected_gen = live_gen or ep_gen
        if self.source == "real" and not expected_gen:
            raise EndpointError("proof_generation_required",
                                "真实来源缺少有效绑定代次（binding_generation）")
        proof_db_path = self.proof_db.resolve()
        with closing(sqlite3.connect(proof_db_path.as_uri() + "?mode=ro", uri=True, timeout=5.0)) as conn:
            now = time.time()
            cols = {r[1] for r in conn.execute("PRAGMA table_info(proofs)").fetchall()}
            required_real_cols = {
                "nonce", "conv_digest", "tool_name", "args_sha",
                "issued_at", "expires_at", "used",
                "connection_id", "binding_generation", "task_id",
            }
            if req_task:
                required_real_cols.add("attempt_no")
            if queue is not None:
                required_real_cols.update(("approval_mode", "approval_request_id", "approval_receipt_id"))
            if self.source == "real" and queue is None and "approval_mode" in cols:
                raise EndpointError("approval_unavailable", "该证明库须通过受保护人工确认配置启用")
            if self.source == "real" and not required_real_cols.issubset(cols):
                raise EndpointError(
                    "proof_schema_invalid",
                    "真实来源逐调用证明表缺少连接、绑定代次、任务或尝试字段，拒绝旧表准入",
                )
            self._verify_trusted_connection(
                conn, eff_conn=eff_conn, expected_gen=expected_gen, now=now,
                connection_proof=connection_proof,
            )
            if self.source == "real" and (
                not isinstance(proof_nonce, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", proof_nonce)
            ):
                raise EndpointError("proof_nonce_required", "真实调用须携带该次宿主签发的证明编号")
            clauses = [
                "lower(conv_digest) = ?",
                "tool_name = ?",
                "args_sha = ?",
                "used = 0",
                "issued_at <= ?",
                "expires_at > ?",
                "typeof(issued_at) IN ('real', 'integer')",
                "typeof(expires_at) IN ('real', 'integer')",
                "issued_at > 0 AND issued_at < expires_at AND expires_at < 253402300800",
            ]
            params: list[Any] = [self.expected_conv_digest, name, args_sha, now, now]
            if intent is not None:
                clauses.extend(("approval_mode = ?", "approval_request_id COLLATE BINARY = ?"))
                params.extend((intent.approval_mode(), approval_request_id))
            branch_role = ""
            expected_attempt = None
            if self.source == "real":
                clauses.append("connection_id = ?")
                params.append(eff_conn)
                clauses.append("binding_generation = ?")
                params.append(expected_gen)
                clauses.append("task_id = ?")
                params.append(req_task)
                if req_task:
                    # Use the ledger's current branch. Model tool arguments do
                    # not supply the attempt expected by the proof issuer.
                    self.service._mcp_binding(self.endpoint)
                    try:
                        proof_branch = self.service._mcp_branch(req_task, self.endpoint)
                    except DomainError as exc:
                        if exc.code != "mcp_branch_missing":
                            raise
                        raise EndpointError("proof_denied", "当前任务没有该端点的绑定分支") from exc
                    branch_role = str(proof_branch["role"])
                    expected_attempt = int(proof_branch["current_attempt"] or 0)
            else:
                if "connection_id" in cols and eff_conn:
                    clauses.append("connection_id = ?")
                    params.append(eff_conn)
                if "binding_generation" in cols and expected_gen:
                    clauses.append("(binding_generation = '' OR binding_generation = ?)")
                    params.append(expected_gen)
                if "task_id" in cols and req_task:
                    clauses.append("(task_id = '' OR task_id = ?)")
                    params.append(req_task)
            select_fields = "nonce, attempt_no" if expected_attempt is not None else "nonce"
            sql = f"SELECT {select_fields} FROM proofs WHERE " + " AND ".join(clauses)
            nonce_match = "nonce = ?"
            if self.source == "real":
                nonce_match = "typeof(nonce) = 'text' AND nonce COLLATE BINARY = ?"
                row = conn.execute(
                    sql + f" AND {nonce_match} AND (SELECT count(*) FROM proofs WHERE {nonce_match}) = 1",
                    [*params, proof_nonce, proof_nonce],
                ).fetchone()
            else:
                row = conn.execute(sql + " ORDER BY issued_at ASC LIMIT 1", params).fetchone()
            if row is None:
                raise EndpointError("proof_denied", "逐调用证明缺失、连接/代次/任务/尝试不匹配、已过期或已使用")
            matched_nonce = proof_nonce if self.source == "real" else str(row[0])
            matched_attempt = row[1] if expected_attempt is not None else None
            if expected_attempt is not None:
                # A claim can return the current attempt or create its successor.
                # The supplied proof must target the attempt actually committed.
                last_allowed = expected_attempt + int(name == "trisession_claim_task")
                if type(matched_attempt) is not int or not expected_attempt <= matched_attempt <= last_allowed:
                    raise EndpointError("proof_denied", "逐调用证明绑定的尝试与当前任务不符")

        state: dict[str, Any] = {"consumed": False}
        if (name == "trisession_send_message" and self.source == "real"
                and self.service._shared_ledger_test and intent is None):
            raise EndpointError("proof_denied", "同账本消息必须绑定已验证的宿主调用")
        if (name == "trisession_send_message" and intent is not None
                and self.service._shared_ledger_test):
            # The request ID is derived server-side from the registered endpoint,
            # connection, generation and native host call ID; never trust model args.
            state["message_call_id"] = intent.request_id
        if intent is not None:
            state["artifact_guard"] = queue.hold_artifacts(intent)

        def _read_attempt(conn: sqlite3.Connection) -> int:
            row = conn.execute(
                "SELECT current_attempt, session_key FROM branches WHERE task_id = ? AND role = ?",
                (req_task, branch_role),
            ).fetchone()
            if row is None or row[1] != session_key:
                raise DomainError("proof_denied", "逐调用证明绑定的任务分支已变更")
            return int(row[0] or 0)

        def _check_attempt(conn: sqlite3.Connection) -> None:
            if _read_attempt(conn) != expected_attempt:
                raise DomainError("proof_denied", "逐调用证明绑定的任务尝试已变更")
            if intent is not None:
                queue.require_proof(approval_request_id, proof_nonce, eff_conn, name, args_sha, self)
                queue.assert_snapshot(conn, intent)

        if expected_attempt is not None:
            state["check_attempt"] = _check_attempt

        def _consume_now(tx_conn: sqlite3.Connection) -> None:
            if state["consumed"]:
                return
            if not tx_conn.in_transaction:
                raise DomainError("proof_transaction_required", "证明消费必须在账本事务中执行")
            try:
                if intent is not None:
                    queue.require_proof(approval_request_id, proof_nonce, eff_conn, name, args_sha, self)
                actual_attempt = _read_attempt(tx_conn) if expected_attempt is not None else None
                if actual_attempt != matched_attempt:
                    raise DomainError("proof_denied", "缺少此次操作实际尝试的逐调用证明")
                # 账本与证明使用同一 SQLite 跨库提交。两库必须是同盘持久文件，
                # 使用持久回滚日志。mode=rw 保证丢失的证明库不会被重新创建。
                ledger_path = self.service.store.db_path.resolve()
                if proof_db_path.stat().st_dev != ledger_path.stat().st_dev or proof_db_path.samefile(ledger_path):
                    raise DomainError("proof_store_invalid", "证明库必须是与账本同卷的独立文件")
                tx_conn.execute("ATTACH DATABASE ? AS call_proofs", (proof_db_path.as_uri() + "?mode=rw",))
                for db in ("main", "call_proofs"):
                    mode = tx_conn.execute(f"PRAGMA {db}.journal_mode").fetchone()[0]
                    sync = tx_conn.execute(f"PRAGMA {db}.synchronous").fetchone()[0]
                    if mode != "delete" or int(sync) < 2:
                        raise DomainError("proof_store_invalid", "证明原子提交要求两库使用 DELETE 日志与 FULL 同步")
                # Acquire the attached writer before reading expiry timestamps. A busy
                # database can delay admission past the originally observed time.
                tx_conn.execute("UPDATE call_proofs.proofs SET used=used WHERE 0")
                if intent is not None:
                    queue.assert_artifacts(intent)
                ts_now = time.time()
                self._verify_trusted_connection(
                    tx_conn, eff_conn=eff_conn, expected_gen=expected_gen, now=ts_now,
                    connection_proof=connection_proof, attached=True,
                )
                current_params = list(params)
                current_params[3:5] = [ts_now, ts_now]
                scope_clause = ""
                if actual_attempt is not None:
                    scope_clause = " AND typeof(attempt_no) = 'integer' AND attempt_no = ?"
                    current_params.append(actual_attempt)
                if self.source == "real":
                    scope_clause += f" AND (SELECT count(*) FROM call_proofs.proofs WHERE {nonce_match}) = 1"
                    current_params.append(matched_nonce)
                cur = tx_conn.execute(
                    f"UPDATE call_proofs.proofs SET used = 1, used_at = ? WHERE {nonce_match} AND "
                    + " AND ".join(clauses) + scope_clause,
                    (ts_now, matched_nonce, *current_params),
                )
                if cur.rowcount != 1:
                    raise DomainError("proof_denied", "逐调用证明在提交边界已被消费、已过期或归属发生变化")
                if intent is not None:
                    from .approval import WRITE_TOOLS, MESSAGE_TOOLS

                    if name in WRITE_TOOLS:
                        if intent.task_start_authorized:
                            from .shared_task_start import require_policy
                            require_policy(tx_conn, self.service, req_task, branch_role, name, actual_attempt)
                            if tx_conn.execute(
                                "INSERT OR IGNORE INTO task_policy_uses(task_id,role,tool,request_id,approval_mode)"
                                " VALUES (?,?,?,?,?)",
                                (req_task, branch_role, name, intent.request_id, intent.approval_mode()),
                            ).rowcount != 1:
                                raise DomainError("task_preauthorization_spent", "该动作的任务预授权已消费")
                        kind = "claim" if name == "trisession_claim_task" else "handback"
                        receipt = tx_conn.execute(
                            "SELECT receipt_id FROM receipts WHERE task_id=? AND role=? AND attempt_no=? "
                            "AND kind=? AND run_no=? AND state='accepted'",
                            (req_task, branch_role, str(actual_attempt), kind,
                             "0" if kind == "claim" else str(arguments.get("runNo", 1))),
                        ).fetchall()
                        if len(receipt) != 1:
                            raise DomainError("approval_receipt_missing", "无法将审批唯一绑定到有效业务回执")
                        tx_conn.execute("UPDATE call_proofs.proofs SET approval_receipt_id=? WHERE nonce COLLATE BINARY=?",
                                        (receipt[0][0], matched_nonce))
                    elif name in MESSAGE_TOOLS:
                        from .core import digest
                        mid = "M-" + digest({"endpoint": self.endpoint_id, "task": req_task,
                                             "attempt": actual_attempt, "generation": expected_gen,
                                             "call": intent.request_id})[:32]
                        rows = tx_conn.execute(
                            "SELECT msg_id FROM messages WHERE msg_id=? AND task_id=? AND from_role=? "
                            "AND to_role=? AND state='delivered'", (mid, req_task, branch_role,
                                                                       arguments.get("toRole")),
                        ).fetchall()
                        if len(rows) != 1:
                            raise DomainError("approval_receipt_missing", "无法将证明唯一绑定到已送达消息")
                        tx_conn.execute("UPDATE call_proofs.proofs SET approval_receipt_id=? WHERE nonce COLLATE BINARY=?",
                                        (mid, matched_nonce))
                state["consumed"] = True
            except EndpointError as exc:
                raise DomainError(exc.code, exc.message) from exc
            except (OSError, sqlite3.Error) as exc:
                raise DomainError("proof_store_unavailable", "证明库无法参加账本事务") from exc

        return expected_gen, _consume_now, state

    def call(self, name: str, arguments: dict[str, Any], *, connection_id: str = "",
             connection_proof: str = "", proof_nonce: str = "", approval_request_id: str = "") -> dict[str, Any]:
        self.observe("tools/call", name)
        try:
            arguments = self._check_schema(name, arguments)
            if name not in getattr(self, "_tool_names", TOOL_NAMES):
                return self._error("tool_unknown", f"未知工具：{name}")
            # 经受保护协调器管道转发时：绝不在客户端抢本地 hub.global.lock，也绝不在客户端自审 proof/endpoint；
            # 统一交给协调器唯一写入服务进程从受保护本地 config 加载注册、核验逐调用 proof 与 roots 后落盘。
            if self.coordinator_pipe:
                try:
                    return self._forward_tool_via_pipe(
                        name, arguments, connection_id=connection_id, connection_proof=connection_proof,
                        proof_nonce=proof_nonce, approval_request_id=approval_request_id,
                    )
                except (TimeoutError, ConnectionError, ValueError):
                    if approval_request_id:
                        return self._error("coordinator_result_unknown", "只可按原审批请求读回")
                    raise
            if self.source == "real" and not self._is_coordinator_internal:
                raise EndpointError(
                    "real_single_writer_required",
                    "真实模式 MCP 工具必须通过受保护协调器，拒绝本地执行",
                )
            if self.source == "real":
                binding = self.service.binding(str(self.endpoint.get("sessionKey") or "")) or {}
                if ("opencode" in (binding.get("harness"), self.endpoint.get("hostType"))
                        and not self.service._opencode_matches(binding)):
                    raise EndpointError("host_dispatch_unavailable",
                                        "OpenCode native dispatch and readback are not connected")
                if (name in ("trisession_claim_task", "trisession_submit_result")
                        and "kimiwork" in (binding.get("harness"), self.endpoint.get("hostType"))
                        and self.service._approval_queue is None):
                    raise EndpointError("approval_unavailable",
                                        "Kimi Work 写操作必须经受保护协调器人工审批")
                if (name in ("trisession_claim_task", "trisession_submit_result")
                        and "kimicode" in (binding.get("harness"), self.endpoint.get("hostType"))
                        and not self._protected_manual):
                    dep, _ = self.service._load_deployment()
                    if dep and dep.get("kimicode_manual") is not None:
                        raise EndpointError("approval_unavailable", "Kimi Code 写操作必须经受保护的原会话审批")
                if (name in ("trisession_claim_task", "trisession_submit_result")
                        and "antigravity" in (binding.get("harness"), self.endpoint.get("hostType"))):
                    dep, _ = self.service._load_deployment()
                    if dep and dep.get("antigravity_manual") is not None and (
                            not self._protected_manual or not approval_request_id):
                        raise EndpointError("approval_required", "Antigravity requires protected hook approval")
            if name == "trisession_submit_result":
                self._check_roots(arguments)
            expected_gen, consume_cb, consume_state = self._prepare_per_call_proof(
                name, arguments, connection_id=connection_id, connection_proof=connection_proof,
                proof_nonce=proof_nonce, approval_request_id=approval_request_id,
            )
            check_attempt = consume_state.get("check_attempt")
            from contextlib import nullcontext

            with consume_state.get("artifact_guard", nullcontext()):
                with self.service._with_proof_consumer(consume_cb, state_guard=check_attempt):
                    result = self._dispatch_tool_locked(
                        name, arguments, expected_binding_generation=expected_gen,
                        message_call_id=consume_state.get("message_call_id", ""))
                # 只读工具或幂等无写入成功返回：二次复核绑定未撤销/未换绑后消费证明；若已失效则拒绝且不返回正文、证明消费 0
                if not result.get("isError") and consume_cb is not None and not consume_state["consumed"]:
                    with self.service.store.connect() as chk_conn:
                        chk_conn.execute("BEGIN IMMEDIATE")
                        self.service._assert_binding_active_in_tx(
                            chk_conn, str(self.endpoint.get("sessionKey") or ""), expected_gen,
                        )
                        if check_attempt is not None:
                            check_attempt(chk_conn)
                        consume_cb(chk_conn)
                        chk_conn.execute("COMMIT")
            return result
        except DomainError as exc:
            return self._error(exc.code, exc.message)
        except EndpointError as exc:
            return self._error(exc.code, exc.message)
        except Exception as exc:  # 不把异常原文（可能含路径）直接回给模型
            return self._error("internal_error", f"{type(exc).__name__}")

    def _forward_tool_via_pipe(self, name: str, arguments: dict[str, Any], *,
                               connection_id: str, connection_proof: str, proof_nonce: str,
                               approval_request_id: str = "") -> dict[str, Any]:
        from .admin_auth import call_admin_pipe

        tool_to_op = {
            "trisession_list_tasks": "list_mcp_tasks",
            "trisession_claim_task": "claim_mcp_task",
            "trisession_submit_result": "submit_mcp_result",
            "trisession_send_message": "send_mcp_message",
            "trisession_read_inbox": "read_mcp_inbox",
        }
        op = tool_to_op.get(name, "")
        if not op:
            return self._error("tool_unknown", f"未知工具：{name}")
        eff_conn = str(connection_id or self.expected_connection_id or "").strip()
        # 绝不向协调器发送客户端自报 proof_db / expected_conv_digest / expected_session_id / expected_workspace / roots；
        # 全部证明来源与端点配置均由受保护协调器服务端权威加载；并在发送任何载荷前核验对端服务端真实 Windows 身份。
        resp = call_admin_pipe(
            self.coordinator_pipe,
            {
                "op": op,
                "endpoint_id": self.endpoint_id,
                "tool_name": name,
                "tool_args": arguments,
                "connection_id": eff_conn,
                "connection_proof": connection_proof,
                "proof_nonce": proof_nonce,
                "approval_request_id": approval_request_id,
            },
            timeout_sec=self._pipe_timeout_sec,
            expected_server_sid=self._expected_server_sid,
            expected_server_mode=self._expected_server_mode,
            require_server_identity=(self.source == "real"),
        )
        if isinstance(resp.get("mcp_result"), dict):
            return resp["mcp_result"]
        if not resp.get("ok"):
            return self._error(
                str(resp.get("code") or "coordinator_pipe_error"),
                str(resp.get("error") or "协调器管道执行失败"),
            )
        return {"content": [{"type": "text", "text": json.dumps(resp, ensure_ascii=False)}],
                "structuredContent": resp}

    def approval_request(self, method: str, params: dict[str, Any], *, connection_id: str = "") -> dict[str, Any]:
        from .admin_auth import call_admin_pipe

        if self.source != "real" or not self.coordinator_pipe or self.endpoint_id != "dsh":
            return {"ok": False, "code": "approval_unavailable"}
        keys = ({"tool_name", "tool_args", "host_call_id", "connection_proof"}
                if method == "approval_request" else {"request_id", "cancel", "connection_proof"})
        if set(params) != keys:
            return {"ok": False, "code": "approval_bad_request"}
        try:
            return call_admin_pipe(
                self.coordinator_pipe, {**params, "op": method, "endpoint_id": self.endpoint_id,
                                        "connection_id": connection_id or self.expected_connection_id},
                timeout_sec=self._pipe_timeout_sec, expected_server_sid=self._expected_server_sid,
                expected_server_mode=self._expected_server_mode, require_server_identity=True,
            )
        except (OSError, ValueError):
            return {"ok": False, "code": "approval_transport_unavailable"}

    def _dispatch_tool_locked(self, name: str, arguments: dict[str, Any],
                              *, expected_binding_generation: str = "", message_call_id: str = "") -> dict[str, Any]:
            if name == "trisession_list_tasks":
                rows = self.service.list_mcp_tasks(
                    endpoint=self.endpoint, task_id=arguments.get("taskId") or None)
                return {"content": [{"type": "text",
                                     "text": json.dumps({"ok": True, "tasks": rows},
                                                        ensure_ascii=False)}],
                        "structuredContent": {"ok": True, "tasks": rows}}
            if name == "trisession_claim_task":
                task_id = str(arguments.get("taskId") or "").strip()
                if not task_id:
                    return self._error("bad_arguments", "缺少 taskId")
                result = self.service.claim_mcp_task(
                    endpoint=self.endpoint, task_id=task_id,
                    expected_binding_generation=expected_binding_generation,
                )
                return {"content": [{"type": "text",
                                     "text": json.dumps(result, ensure_ascii=False)}],
                        "structuredContent": result}
            if name == "trisession_send_message":
                task_id = str(arguments.get("taskId") or "").strip()
                to_role = str(arguments.get("toRole") or "").strip()
                kind = str(arguments.get("kind") or "").strip()
                reply_to = str(arguments.get("replyTo") or "").strip()
                if not task_id or not to_role:
                    return self._error("bad_arguments", "缺少 taskId/toRole")
                if kind == "answer" and not reply_to:
                    return self._error("bad_arguments", "answer 必须带 replyTo")
                result = self.service.send_mcp_message(
                    endpoint=self.endpoint, task_id=task_id, to_role=to_role,
                    kind=kind, body=str(arguments.get("body") or ""), reply_to=reply_to,
                    refs=arguments.get("refs") or [],
                    expected_binding_generation=expected_binding_generation, _verified_call_id=message_call_id)
                if not result.get("ok"):
                    return self._error(str(result.get("code") or "message_not_delivered"), "消息未确认送达")
                return {"content": [{"type": "text",
                                     "text": json.dumps(result, ensure_ascii=False)}],
                        "structuredContent": result}
            if name == "trisession_read_inbox":
                task_id = str(arguments.get("taskId") or "").strip() or None
                rows = self.service.read_mcp_inbox(
                    endpoint=self.endpoint, task_id=task_id,
                    include_archived=bool(arguments.get("includeArchived") or False))
                return {"content": [{"type": "text",
                                     "text": json.dumps({"ok": True, "messages": rows},
                                                        ensure_ascii=False)}],
                        "structuredContent": {"ok": True, "messages": rows}}
            if name == "trisession_submit_result":
                self._check_roots(arguments)
                result = self.service.submit_mcp_result(
                    endpoint=self.endpoint,
                    task_id=str(arguments.get("taskId") or ""),
                    claim_receipt_id=str(arguments.get("claimReceiptId") or ""),
                    summary=str(arguments.get("summary") or ""),
                    assertions=arguments.get("assertions") or [],
                    evidence=arguments.get("evidence") or [],
                    artifacts=arguments.get("artifacts") or [],
                    run_no=int(arguments.get("runNo") or 1),
                    message_refs=arguments.get("messageRefs") or [],
                    expected_binding_generation=expected_binding_generation)
                if not result.get("ok"):
                    return self._error(str(result.get("code") or "submit_rejected"), "交回未获接受")
                return {"content": [{"type": "text",
                                     "text": json.dumps(result["readback"], ensure_ascii=False)}],
                        "structuredContent": result["readback"]}
            return self._error("tool_unknown", f"未知工具：{name}")


def handle_message(server: ToolServer, message: dict[str, Any],
                   *, connection_id: str = "") -> dict[str, Any] | None:
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "params must be an object"}}
    if method == "initialize":
        server.observe("initialize")
        requested = str(params.get("protocolVersion") or "")
        negotiated = requested if requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
        return {"jsonrpc": "2.0", "id": msg_id,
                "result": {"protocolVersion": negotiated,
                           "capabilities": {"tools": {"listChanged": False}},
                           "serverInfo": SERVER_INFO}}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        server.observe("tools/list")
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": getattr(server, "tools", TOOLS)}}
    if method in ("trisession/approval_request", "trisession/approval_status"):
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "params 必须是对象"}}
        result = server.approval_request(method.split("/")[-1], params, connection_id=connection_id)
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {"jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32602, "message": "arguments 必须是对象"}}
        meta = params.get("_meta")
        connection_proof = meta.get("trisessionConnectionProof", "") if isinstance(meta, dict) else ""
        proof_nonce = meta.get("trisessionProofNonce", "") if isinstance(meta, dict) else ""
        approval_request_id = meta.get("trisessionApprovalRequestId", "") if isinstance(meta, dict) else ""
        return {"jsonrpc": "2.0", "id": msg_id,
                "result": server.call(
                    name, arguments, connection_id=connection_id, connection_proof=connection_proof,
                    proof_nonce=proof_nonce, approval_request_id=approval_request_id,
                )}
    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": -32601, "message": f"method not found: {method}"}}


def serve_stdio(server: ToolServer) -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        response = handle_message(server, message)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


class _Handler(BaseHTTPRequestHandler):
    server_version = "trisession-mcp/0.1"
    tool_server: ToolServer
    http_token: str = ""

    def _send_json(self, code: int, payload: dict[str, Any],
                   extra: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self._send_json(405, {"ok": False, "error": "SSE not supported; use POST /mcp"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.split("?")[0] != "/mcp":
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        if not self.http_token:
            self._send_json(503, {"ok": False, "error": "auth_not_configured"})
            return
        supplied = self.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied, f"Bearer {self.http_token}"):
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return
        origin = self.headers.get("Origin", "")
        if origin:
            host = (urlparse(origin).hostname or "").lower()
            if host not in ("127.0.0.1", "localhost", "::1"):
                self._send_json(403, {"ok": False, "error": "origin_forbidden"})
                return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:
            self._send_json(400, {"ok": False, "error": "bad_body"})
            return
        try:
            message = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            self._send_json(400, {"ok": False, "error": "bad_json"})
            return
        if not isinstance(message, dict):
            self._send_json(400, {"ok": False, "error": "single_message_required"})
            return
        if message.get("method") == "initialize":
            session_id = uuid.uuid4().hex
            now = time.time()
            with _SESSIONS_LOCK:
                for key, item in list(_SESSIONS.items()):
                    if now - item["created"] > SESSION_TTL_SECONDS:
                        _SESSIONS.pop(key, None)
                requested = str((message.get("params") or {}).get("protocolVersion") or "")
                negotiated = requested if requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
                _SESSIONS[session_id] = {
                    "endpoint": self.tool_server.endpoint["endpointId"],
                    "server_id": id(self.tool_server),
                    "source": self.tool_server.source,
                    "created": now,
                    "protocol": negotiated,
                }
            response = handle_message(self.tool_server, message, connection_id=session_id)
            self._send_json(200, response, {"Mcp-Session-Id": session_id})
            return
        session_id = self.headers.get("Mcp-Session-Id", "")
        if not session_id:
            self._send_json(400, {"ok": False, "error": "missing_session"})
            return
        with _SESSIONS_LOCK:
            session = _SESSIONS.get(session_id)
            if (not session
                    or session["endpoint"] != self.tool_server.endpoint["endpointId"]
                    or session.get("server_id") != id(self.tool_server)
                    or session.get("source") != self.tool_server.source
                    or time.time() - session["created"] > SESSION_TTL_SECONDS):
                self._send_json(401, {"ok": False, "error": "invalid_session"})
                return
            supplied_protocol = self.headers.get("MCP-Protocol-Version", "")
            if supplied_protocol and supplied_protocol != session.get("protocol"):
                self._send_json(400, {"ok": False, "error": "unsupported_protocol_version"})
                return
        response = handle_message(self.tool_server, message, connection_id=session_id)
        if response is None:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send_json(200, response)

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def serve_http(server: ToolServer, host: str, port: int, token: str = "") -> int:
    if host not in ("127.0.0.1", "::1", "localhost"):
        print(json.dumps({"ok": False, "error": "non_loopback_host"}, ensure_ascii=False),
              flush=True)
        return 2
    if not token:
        print(json.dumps({"ok": False, "error": "auth_required",
                          "detail": "HTTP 模式默认要求客户端 Bearer 鉴权"}, ensure_ascii=False),
              flush=True)
        return 2
    handler = type("BoundHandler", (_Handler,),
                   {"tool_server": server, "http_token": token})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    print(json.dumps({"ok": True, "transport": "http",
                      "url": f"http://{host}:{httpd.server_address[1]}/mcp",
                      "endpoint": server.endpoint["endpointId"]}, ensure_ascii=False), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="trisession-mcp")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--endpoint", default=os.environ.get("TRISESSION_MCP_ENDPOINT", ""))
    parser.add_argument("--state-dir", default=os.environ.get("TRISESSION_STATE_DIR", ""))
    parser.add_argument("--config-dir", default=os.environ.get("TRISESSION_CONFIG_DIR", ""))
    parser.add_argument("--source", default=os.environ.get("TRISESSION_SOURCE", "synthetic"))
    parser.add_argument("--mode", default=os.environ.get("TRISESSION_ADAPTER_MODE", "synthetic"))
    parser.add_argument("--expected-session-id", default=os.environ.get("TRISESSION_EXPECTED_SESSION_ID", ""))
    parser.add_argument("--expected-workspace", default=os.environ.get("TRISESSION_EXPECTED_WORKSPACE", ""))
    parser.add_argument("--proof-db", default=os.environ.get("TRISESSION_PROOF_DB", ""))
    parser.add_argument("--expected-conv-digest", default=os.environ.get("TRISESSION_EXPECTED_CONV_DIGEST", ""))
    parser.add_argument("--coordinator-pipe", default=os.environ.get("TRISESSION_COORDINATOR_PIPE", ""))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args(argv)
    impl = Path(__file__).resolve().parents[2]
    root = Path(args.state_dir) if args.state_dir else impl / "state"
    config = Path(args.config_dir) if args.config_dir else impl / "config"
    if not args.endpoint:
        print(json.dumps({"ok": False, "error": "缺少 --endpoint/TRISESSION_MCP_ENDPOINT"},
                         ensure_ascii=False), flush=True)
        return 2
    try:
        server = ToolServer(root, config, args.endpoint, source=args.source, mode=args.mode,
                            expected_session_id=args.expected_session_id,
                            expected_workspace=args.expected_workspace,
                            proof_db=Path(args.proof_db) if args.proof_db else None,
                            expected_conv_digest=args.expected_conv_digest,
                            coordinator_pipe=args.coordinator_pipe)
    except EndpointError as exc:
        print(json.dumps({"ok": False, "error": exc.code, "detail": exc.message},
                         ensure_ascii=False), flush=True)
        return 2
    if args.transport == "http":
        token = os.environ.get("TRISESSION_MCP_HTTP_TOKEN", "")
        if not token:
            print(json.dumps({"ok": False, "error": "auth_required",
                              "detail": "设置 TRISESSION_MCP_HTTP_TOKEN 后启动 HTTP MCP"},
                             ensure_ascii=False), flush=True)
            return 2
        return serve_http(server, args.host, args.port, token=token)
    return serve_stdio(server)


if __name__ == "__main__":
    raise SystemExit(main())

