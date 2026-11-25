"""Team up v2.4.0 只读控制台的同源回环代理入口。

- 静态托管 `window/teamup_v24/`（零修改 Kimi v2.4.0 候选资产），不触碰冻结的 `window/kimi_vendor/`。
- 严格只读：仅允许 GET/HEAD，所有其他 HTTP 方法统一返回 405 JSON 并附 Allow: GET, HEAD。
- 安全边界：
  - 排他绑定回环端口（Windows 下 SO_EXCLUSIVEADDRUSE + allow_reuse_address=False）；
  - 校验请求 Host 仅限回环主机（防 DNS Rebinding），附加 nosniff 与 X-Frame-Options: DENY；
  - 上游 URL 仅允许无路径/无查询/无凭据回环地址，禁重定向、禁系统代理、限制响应体积；
  - `TRISESSION_BOARD_TOKEN` 仅留在服务端进程注入上游 `X-Board-Token` 头，不暴露给浏览器。
- 诚实健康态（fail-closed）：仅显式 synthetic 账本在 HTTP 200 时标注「合成 / 在线」；
  其余来源（含 real / native-bridge / 裸 snapshot / 缺失来源）一律按真实来源严格遵循
  `connectedToNativeSessions is True`，绝不伪造在线。
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

WINDOW_DIR = Path(__file__).resolve().parent
TEAMUP_DIR = WINDOW_DIR / "teamup_v24"
MAX_UPSTREAM_BYTES = 2 * 1024 * 1024
MAX_TASK_CACHE_SIZE = 256
STATIC_FILES = {
    "index.html": "text/html; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "sample-data.js": "application/javascript; charset=utf-8",
}
_VALID_TASK_REF = re.compile(r"^T-[A-Z0-9][A-Z0-9-]{0,55}$")
_CANONICAL_TASK_ID = re.compile(r"^(T-\d{8}-\d{6}-)([0-9A-Fa-f]{6})$")
_TASK_PSEUDO = re.compile(r"^TASK-([A-Z0-9]{4,32})$")
_HEX_REF = re.compile(r"^[A-Z]+-([0-9A-F]{8,16})$")
_HOST_LOOPBACK = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$", re.IGNORECASE)
_ROLE_ALIAS = {
    "kimi": "kimicode",
    "kimi-code": "kimicode",
    "kimi-work": "kimiwork",
    "z-code": "zcode",
}
_KNOWN_ROLES = frozenset({
    "codex", "antigravity", "opencode", "dsh", "kimicode", "kimiwork", "zcode",
})


class _ExclusiveLoopbackServer(ThreadingHTTPServer):
    """Windows 排他占用回环端口，拒绝第二实例静默复用。"""

    allow_reuse_address = False
    allow_reuse_port = False

    def server_bind(self) -> None:  # noqa: D401
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def validate_loopback_url(board_url: str) -> str:
    parsed = urllib.parse.urlparse(board_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("看板地址必须是 http(s)")
    if (parsed.hostname or "").lower() not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("看板地址必须是回环地址")
    if parsed.username or parsed.password:
        raise ValueError("看板地址不得携带凭据")
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        raise ValueError("看板地址不得携带路径、参数、查询串或片段")
    _ = parsed.port  # 触发非法端口串的 ValueError
    return f"{parsed.scheme}://{parsed.netloc}"


def normalize_upstream_task_query(raw_task: str) -> str:
    """将展示层大写任务号 T-YYYYMMDD-HHMMSS-HEX6 的尾段归一化为小写以匹配 SQLite 主键。"""
    text = str(raw_task or "").strip()
    match = _CANONICAL_TASK_ID.fullmatch(text)
    if match:
        return match.group(1).upper() + match.group(2).lower()
    return text


def _fetch_upstream(base_url: str, path: str, token: str,
                    timeout: float = 2.0) -> tuple[int, dict[str, Any]]:
    url = validate_loopback_url(base_url) + path
    request = urllib.request.Request(url, method="GET")
    request.add_header("Accept", "application/json")
    if token:
        request.add_header("X-Board-Token", token)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw_bytes = response.read(MAX_UPSTREAM_BYTES + 1)
            if len(raw_bytes) > MAX_UPSTREAM_BYTES:
                return 502, {"ok": False, "error": "upstream_response_too_large"}
            try:
                payload = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return 502, {"ok": False, "error": "bad_upstream_json"}
            if not isinstance(payload, dict):
                return 502, {"ok": False, "error": "bad_upstream_payload"}
            return int(response.status), payload
    except urllib.error.HTTPError as exc:
        if 300 <= int(exc.code) < 400:
            return 502, {"ok": False, "error": "upstream_redirect_rejected"}
        try:
            body = json.loads(exc.read(65536).decode("utf-8"))
            if not isinstance(body, dict):
                body = {"ok": False, "error": f"http_{exc.code}"}
        except Exception:
            body = {"ok": False, "error": f"http_{exc.code}"}
        return int(exc.code), body
    except Exception:
        return 503, {"ok": False, "error": "upstream_unavailable"}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value).strip()
    if text.isascii() and text.isdigit():
        num = int(text)
        return num if num > 0 else None
    return None


def _norm_role(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    text = _ROLE_ALIAS.get(text, text)
    return text if text in _KNOWN_ROLES else "unknown"


def _task_pseudo_id(raw_task_id: str) -> str:
    return "TASK-" + hashlib.sha256(raw_task_id.encode("utf-8")).hexdigest()[:8].upper()


def _matches_pseudo(candidate: str, snap_raw_id: str) -> bool:
    if not candidate or not _TASK_PSEUDO.fullmatch(snap_raw_id):
        return False
    if _task_pseudo_id(candidate) == snap_raw_id:
        return True
    normed = normalize_upstream_task_query(candidate)
    return normed != candidate and _task_pseudo_id(normed) == snap_raw_id


def _map_public_ref(raw: Any, target_prefix: str, allowed_prefixes: tuple[str, ...]) -> str:
    """将上游公开引用（如 RCP-/REF-/MSG-）映射为 v2.4.0 白名单前缀，不回退成 XXXX。"""
    text = str(raw or "").strip().upper()
    for prefix in allowed_prefixes:
        if text.startswith(f"{prefix}-") and re.fullmatch(r"[A-Z]+-[A-Z0-9][A-Z0-9-]{0,47}", text):
            return text
    match = _HEX_REF.fullmatch(text)
    if match:
        return f"{target_prefix}-{match.group(1)}"
    return f"{target_prefix}-XXXX"


def _canonical_task_ref(
    snapshot_task_id: Any,
    requested_task: str,
    needs_items: list[Any],
    task_ref_cache: dict[str, str] | None = None,
) -> tuple[str, str]:
    """返回 (前端展示 taskRef, 快照原始 ID)，严格按哈希与缓存对齐避免漂移与跨任务错配。"""
    raw = str(snapshot_task_id or "").strip().upper()
    req = str(requested_task or "").strip()
    req_upper = req.upper()

    if _VALID_TASK_REF.fullmatch(raw):
        return raw, raw

    if _TASK_PSEUDO.fullmatch(raw):
        # 1. 若 requested_task 与当前快照哈希一致，直接采用并缓存
        if _VALID_TASK_REF.fullmatch(req_upper) and _matches_pseudo(req, raw):
            if task_ref_cache is not None:
                if len(task_ref_cache) >= MAX_TASK_CACHE_SIZE and raw not in task_ref_cache:
                    task_ref_cache.pop(next(iter(task_ref_cache)))
                task_ref_cache[raw] = req_upper
            return req_upper, raw
        # 2. 在当前待办中寻找与快照哈希精确匹配的真实公开任务号
        for it in needs_items:
            if not isinstance(it, dict):
                continue
            cand = str(it.get("taskId") or "").strip()
            if _VALID_TASK_REF.fullmatch(cand.upper()) and _matches_pseudo(cand, raw):
                if task_ref_cache is not None:
                    if len(task_ref_cache) >= MAX_TASK_CACHE_SIZE and raw not in task_ref_cache:
                        task_ref_cache.pop(next(iter(task_ref_cache)))
                    task_ref_cache[raw] = cand.upper()
                return cand.upper(), raw
        # 3. 待办清零后命中已缓存映射，防止同一任务 taskRef 漂移导致前端清空 Steering 队列
        if task_ref_cache is not None and raw in task_ref_cache:
            return task_ref_cache[raw], raw
        match = _TASK_PSEUDO.fullmatch(raw)
        assert match is not None
        return f"T-{match.group(1)}", raw

    if _VALID_TASK_REF.fullmatch(req_upper) and raw in ("", "NO-TASK"):
        return req_upper, raw
    return "T-IDLE-0000", raw


def _is_explicit_synthetic(snap_envelope: dict[str, Any], inner: dict[str, Any]) -> bool:
    """fail-closed 来源判定：只有显式标注 synthetic 时才视为合成来源，其余一律按 real 处理。"""
    outer_src = snap_envelope.get("source")
    raw_source = inner.get("source")
    inner_kind = (raw_source.get("kind") if isinstance(raw_source, dict)
                  else (raw_source if isinstance(raw_source, str) else ""))
    inner_kind_l = str(inner_kind or "").strip().lower()
    if isinstance(outer_src, str) and outer_src.strip():
        return outer_src.strip().lower() == "synthetic" and inner.get("synthetic") is not False and inner_kind_l != "native-bridge"
    return inner.get("synthetic") is True and inner_kind_l == "synthetic"


def _norm_verification(value: Any) -> str:
    raw = (
        value.get("comparisonStatus") or value.get("verificationState") or value.get("status")
        if isinstance(value, dict) else value
    )
    text = str(raw or "").strip().lower()
    if text in ("match", "verified", "verified-current"):
        return "match"
    if text == "mismatch":
        return "mismatch"
    return "unknown"


def _worst_verification(statuses: list[str]) -> str:
    if not statuses:
        return "unknown"
    if any(s == "mismatch" for s in statuses):
        return "mismatch"
    if all(s == "match" for s in statuses):
        return "match"
    return "unknown"


def _extract_current_attempt_delivery(
    agent: dict[str, Any],
    current_attempt_id: str,
    current_attempt_no: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None, str]:
    """仅抽取属于 current_attempt_id 的回执、评审、工件与证据校验（严禁旧尝试推进当前卡片）。

    返回 (changes列表, 当前returned回执, 当前acceptance评审, 整份交付综合verification)。
    """
    session_ref = _map_public_ref(agent.get("sessionRef"), "MSK", ("MSK",))
    if isinstance(agent.get("changes"), list):
        out_direct: list[dict[str, Any]] = []
        for ch in agent["changes"]:
            if not isinstance(ch, dict):
                continue
            out_direct.append({
                "ref": _map_public_ref(ch.get("ref") or ch.get("publicRef") or ch.get("id"), "ART", ("ART", "EVD")),
                "evidenceRef": _map_public_ref(ch.get("evidenceRef") or ch.get("evidence"), "EVD", ("EVD",)),
                "sessionRef": _map_public_ref(ch.get("sessionRef") or session_ref, "MSK", ("MSK",)),
                "verification": ch.get("verification") or "unknown",
            })
        overall = _worst_verification([_norm_verification(c.get("verification")) for c in out_direct]) if out_direct else "unknown"
        return out_direct, None, None, overall

    def _same_attempt(item: dict[str, Any]) -> bool:
        item_att = str(item.get("attemptId") or "").strip()
        if current_attempt_id:
            return bool(item_att) and item_att == current_attempt_id
        if current_attempt_no is not None:
            item_no = _positive_int(item.get("attemptNo"))
            return item_no == current_attempt_no if item_no is not None else (not item_att)
        return not item_att

    returned_receipts = [
        r for r in _as_list(agent.get("receipts"))
        if isinstance(r, dict) and r.get("kind") == "returned" and _same_attempt(r)
    ]
    current_returned = returned_receipts[-1] if returned_receipts else None

    matching_acceptances = [
        a for a in _as_list(agent.get("acceptances"))
        if isinstance(a, dict) and _same_attempt(a)
    ]
    current_acceptance = matching_acceptances[-1] if matching_acceptances else None

    out: list[dict[str, Any]] = []
    evidence_statuses: list[str] = []
    artifact_statuses: list[str] = []
    seen_evd: set[str] = set()

    if current_returned is not None:
        evd_items = [e for e in _as_list(current_returned.get("evidence")) if isinstance(e, dict)]
        primary_evd_raw = (
            (evd_items[0].get("publicRef") if evd_items else None)
            or current_returned.get("publicRef")
            or current_returned.get("sourceRef")
            or current_returned.get("id")
        )
        primary_evd = _map_public_ref(primary_evd_raw, "EVD", ("EVD",))
        for art in _as_list(current_returned.get("artifacts")):
            if not isinstance(art, dict):
                continue
            ver_norm = _norm_verification(art.get("verification"))
            artifact_statuses.append(ver_norm)
            out.append({
                "ref": _map_public_ref(art.get("publicRef") or art.get("id"), "ART", ("ART",)),
                "evidenceRef": primary_evd,
                "sessionRef": session_ref,
                "verification": ver_norm,
            })
        for ev in evd_items:
            ev_ref = _map_public_ref(ev.get("publicRef") or ev.get("id"), "EVD", ("EVD",))
            ev_norm = _norm_verification(ev.get("verification"))
            evidence_statuses.append(ev_norm)
            if ev_ref not in seen_evd:
                seen_evd.add(ev_ref)
                out.append({
                    "ref": ev_ref,
                    "evidenceRef": _map_public_ref(current_returned.get("publicRef") or current_returned.get("id"), "EVD", ("EVD",)),
                    "sessionRef": session_ref,
                    "verification": ev_norm,
                })
        # 若回执层面 receiptHash/verification 显示漂移或缺失，纳入整份交付状态
        rcp_ver = _norm_verification(current_returned.get("verification") or current_returned.get("receiptHash"))
        evidence_statuses.append(rcp_ver)

    if current_acceptance is not None:
        acc_ver_map = current_acceptance.get("evidenceVerifications")
        if isinstance(acc_ver_map, dict):
            for ev_key, ev_val in acc_ver_map.items():
                ev_norm = _norm_verification(ev_val)
                evidence_statuses.append(ev_norm)
                ev_ref = _map_public_ref(ev_key, "EVD", ("EVD",))
                if ev_ref not in seen_evd:
                    seen_evd.add(ev_ref)
                    out.append({
                        "ref": ev_ref,
                        "evidenceRef": _map_public_ref(current_acceptance.get("receiptId") or current_acceptance.get("publicRef"), "EVD", ("EVD",)),
                        "sessionRef": session_ref,
                        "verification": ev_norm,
                    })
                else:
                    for existing_item in out:
                        if existing_item.get("ref") == ev_ref:
                            existing_item["verification"] = _worst_verification(
                                [existing_item.get("verification") or "unknown", ev_norm]
                            )
                            break
        acc_overall = _norm_verification(current_acceptance.get("verification"))
        evidence_statuses.append(acc_overall)

    all_checks = artifact_statuses + evidence_statuses
    overall = _worst_verification(all_checks) if all_checks else "unknown"
    return out, current_returned, current_acceptance, overall


def _stable_task_key(snap_raw_id: str, task_ref: str) -> str:
    """生成跨无待办/首条待办/待办清空/重启恒定不变的任务锚点键。"""
    if _TASK_PSEUDO.fullmatch(snap_raw_id):
        return snap_raw_id
    if _VALID_TASK_REF.fullmatch(task_ref) and task_ref != "T-IDLE-0000":
        return _task_pseudo_id(normalize_upstream_task_query(task_ref))
    return "TASK-IDLE0000"


def adapt_snapshot_and_needs(
    snap_envelope: dict[str, Any],
    needs_payload: dict[str, Any] | None,
    requested_task: str = "",
    task_ref_cache: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """将上游 BoardApp 公开投影适配为 Team up v2.4.0 同轮一致契约（零泄露、零伪造真实在线）。"""
    if not isinstance(snap_envelope, dict):
        raise ValueError("snapshot envelope must be object")
    inner = snap_envelope.get("snapshot") if isinstance(snap_envelope.get("snapshot"), dict) else snap_envelope
    is_real = not _is_explicit_synthetic(snap_envelope, inner)
    source_name = "real" if is_real else "synthetic"
    raw_items = _as_list((needs_payload or {}).get("items")) if isinstance(needs_payload, dict) else []
    raw_task = inner.get("task") if isinstance(inner.get("task"), dict) else {}
    task_ref, snap_raw_id = _canonical_task_ref(
        raw_task.get("id"), requested_task, raw_items, task_ref_cache=task_ref_cache,
    )

    # 仅保留归属于当前展示任务的待办项，支持原公开号、伪名 TASK-XXXX 与哈希反查，严禁跨任务混入
    filtered_needs: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        item_raw = str(item.get("taskId") or "").strip()
        item_upper = item_raw.upper()
        matched = False
        if _TASK_PSEUDO.fullmatch(snap_raw_id):
            if item_upper == snap_raw_id or _matches_pseudo(item_raw, snap_raw_id):
                matched = True
        elif item_upper and item_upper == task_ref:
            matched = True
        if not matched:
            continue
        mapped = dict(item)
        mapped["taskId"] = task_ref
        mapped["role"] = _norm_role(item.get("role"))
        filtered_needs.append(mapped)

    pilot = dict(inner.get("pilot") or {}) if isinstance(inner.get("pilot"), dict) else {}
    needs_dict = needs_payload if isinstance(needs_payload, dict) else {}
    control_role = _norm_role(needs_dict.get("controlRole") or pilot.get("controlRole") or "codex")
    final_acceptor = _norm_role(needs_dict.get("finalAcceptor") or pilot.get("finalAcceptor") or "codex")
    if control_role == "unknown":
        control_role = "codex"
    if final_acceptor == "unknown":
        final_acceptor = "codex"

    raw_source = inner.get("source") if isinstance(inner.get("source"), dict) else {}
    connected_native = bool(raw_source.get("connectedToNativeSessions") is True)
    task_pause = raw_task.get("pause") if isinstance(raw_task.get("pause"), dict) else {}
    pause_active = bool(task_pause.get("pauseActive") is True)
    pause_role = _norm_role(task_pause.get("pauseRole")) if pause_active else "unknown"
    history_ver = raw_task.get("historyVerification") if isinstance(raw_task.get("historyVerification"), dict) else {}
    historical_accepted = bool(history_ver.get("historicalAccepted") is True)
    history_current = str(history_ver.get("current") or "").strip().lower()
    history_gaps = [str(g) for g in _as_list(history_ver.get("gaps")) if str(g).strip()]
    paused_need_roles = {
        it["role"] for it in filtered_needs
        if it.get("kind") == "paused" or it.get("reasonCategory") == "write_lock_unconfirmed"
    }
    plan_unconfirmed_active = any(it.get("kind") == "plan_unconfirmed" for it in filtered_needs)

    adapted_agents: list[dict[str, Any]] = []
    for raw_agent in _as_list(inner.get("agents")):
        if not isinstance(raw_agent, dict):
            continue
        agent_role = "unknown"
        for candidate in (
            raw_agent.get("id"),
            raw_agent.get("harness"),
            raw_agent.get("name"),
            raw_agent.get("role"),
        ):
            parsed_role = _norm_role(candidate)
            if parsed_role != "unknown":
                agent_role = parsed_role
                break
        activity = raw_agent.get("activity") if isinstance(raw_agent.get("activity"), dict) else {}
        act_state = str(activity.get("state") or "needs-verification")
        assignment = raw_agent.get("assignment") if isinstance(raw_agent.get("assignment"), dict) else {}
        raw_attempt_id = str(assignment.get("currentAttemptId") or "")
        safe_attempt_id = "" if re.fullmatch(r"ATT-[0-9A-F]{8}", raw_attempt_id) else raw_attempt_id
        attempt_no = _positive_int(assignment.get("currentAttemptNo")) or _positive_int(raw_agent.get("attemptNo"))
        if not attempt_no:
            nums = [
                n for r in _as_list(raw_agent.get("receipts"))
                if isinstance(r, dict) and (n := _positive_int(r.get("attemptNo"))) is not None
            ]
            if nums:
                attempt_no = max(nums)

        changes, current_returned, current_acceptance, overall_ver = _extract_current_attempt_delivery(
            raw_agent, raw_attempt_id, attempt_no
        )

        # 严格状态映射优先级：
        # 1. 暂停待停写 > 2. 历史已验收·当前待核 / 证据待核 > 3. 已验收 > 4. 已评审待终验 > 5. 已交回 > 6. 执行中/待派工
        projected_state = act_state
        projected_status = ""
        delivery_note = ""
        if (pause_active and pause_role == agent_role) or (agent_role in paused_need_roles):
            projected_state = "paused"
            projected_status = "暂停待停写"
            delivery_note = "暂停待停写确认（原写锁保持）"
        elif historical_accepted:
            branch_drifted = (overall_ver != "match") or (history_current == "needs_verification")
            if branch_drifted:
                projected_state = "needs-verification"
                projected_status = "历史已验收 · 当前待核"
                if overall_ver == "match":
                    overall_ver = "unknown"
                gap_hint = "；".join(history_gaps[:2]) if history_gaps else "交付证据或工件摘要已变化"
                delivery_note = f"历史已验收 · 当前待核（{gap_hint}，原终验记录保留）"
            elif current_returned is not None or current_acceptance is not None:
                projected_state = "accepted"
                projected_status = "已验收"
                overall_ver = "match"
            else:
                projected_state = "needs-verification"
                projected_status = "历史已验收 · 当前待核"
                overall_ver = "unknown"
                delivery_note = "历史已验收 · 当前尝试缺少有效回执证据"
        elif act_state == "needs-verification":
            projected_state = "needs-verification"
            projected_status = "待核"
            if overall_ver == "match":
                overall_ver = "unknown"
            delivery_note = "上游标记待核，请核对当前尝试交付与阻塞原因"
        elif current_acceptance is not None:
            if overall_ver != "match" or current_returned is None:
                projected_state = "needs-verification"
                projected_status = "待核"
                if overall_ver == "match":
                    overall_ver = "unknown"
                delivery_note = "当前尝试证据缺失或漂移，待核"
            else:
                projected_state = "awaiting_codex_acceptance"
                projected_status = "已评审待终验"
        elif current_returned is not None:
            if overall_ver != "match":
                projected_state = "needs-verification"
                projected_status = "待核"
                delivery_note = "当前尝试交回证据缺失或漂移，待核"
            else:
                projected_state = "handed_back"
                projected_status = "已交回"
        elif plan_unconfirmed_active and act_state in ("pending", "pending-receipt"):
            projected_state = "plan_unconfirmed"
            projected_status = "计划待确认"

        agent_online = (
            projected_state not in ("needs-verification", "paused", "blocked")
        ) if not is_real else connected_native
        agent_obj: dict[str, Any] = {
            "id": agent_role,
            "role": agent_role,
            "activity": {"state": projected_state},
            "assignment": {
                "currentAttemptId": safe_attempt_id,
                "currentAttemptNo": attempt_no,
            },
            "online": agent_online,
            "verification": overall_ver,
            "changes": changes,
            "artifactCount": len(changes),
            "historicalAccepted": historical_accepted,
            "historyVerification": {
                "historicalAccepted": historical_accepted,
                "current": history_current or "pending",
            },
        }
        if projected_status:
            agent_obj["status"] = projected_status
        if delivery_note:
            agent_obj["deliveryNote"] = delivery_note
        adapted_agents.append(agent_obj)

    adapted_messages: list[dict[str, Any]] = []
    for msg in _as_list(inner.get("messages")):
        if not isinstance(msg, dict):
            continue
        adapted_messages.append({
            "id": _map_public_ref(msg.get("publicRef") or msg.get("id"), "Q", ("Q", "R")),
            "from": _norm_role(msg.get("from") or msg.get("from_role") or msg.get("senderAgentId")),
            "to": _norm_role(msg.get("to") or msg.get("to_role") or msg.get("recipientAgentId")),
            "state": msg.get("state") or msg.get("status") or "delivered",
            "time": msg.get("time") or msg.get("sentAt") or msg.get("createdAt") or "",
        })

    if is_real:
        adapted_source: Any = {
            "kind": "native-bridge",
            "connectedToNativeSessions": connected_native,
        }
        adapted_health = {"online": connected_native}
    else:
        adapted_source = "synthetic"
        adapted_health = {"online": True}

    stable_key = _stable_task_key(snap_raw_id, task_ref)
    adapted_snapshot = {
        "task": {
            "id": task_ref,
            "stableKey": stable_key,
            "sourceKey": source_name,
            "title": str(raw_task.get("title") or ""),
            "pause": {"pauseActive": pause_active, "pauseRole": pause_role if pause_active else ""},
            "historyVerification": {
                "historicalAccepted": historical_accepted,
                "current": history_current or "pending",
                "gaps": history_gaps,
            },
        },
        "source": adapted_source,
        "health": adapted_health,
        "pilot": {
            "controlRole": control_role,
            "finalAcceptor": final_acceptor,
        },
        "agents": adapted_agents,
        "messages": adapted_messages,
    }
    adapted_needs = {
        "ok": True,
        "product": "Team up",
        "source": source_name,
        "controlRole": control_role,
        "finalAcceptor": final_acceptor,
        "count": len(filtered_needs),
        "items": filtered_needs,
    }
    return {"ok": True, "source": source_name, "snapshot": adapted_snapshot}, adapted_needs


def make_handler(board_url: str, upstream_token: str, default_task: str = "",
                 ui_token: str = ""):
    validated_base = validate_loopback_url(board_url)
    task_ref_cache: dict[str, str] = {}
    cache_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "teamup-v24-window/2.4.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_bytes(self, code: int, body: bytes, content_type: str,
                        extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_json(self, code: int, payload: dict[str, Any],
                       extra_headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, body, "application/json; charset=utf-8", extra_headers=extra_headers)

        def _valid_loopback_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip()
            return bool(host and _HOST_LOOPBACK.fullmatch(host))

        def _check_ui_token(self) -> bool:
            if not ui_token:
                return True
            supplied = self.headers.get("X-Board-Token", "")
            return hmac.compare_digest(supplied.encode("utf-8"), ui_token.encode("utf-8"))

        def _handle_read(self) -> None:
            if not self._valid_loopback_host():
                self._send_json(403, {"ok": False, "error": "forbidden_host"})
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path or "/"
            query = urllib.parse.parse_qs(parsed.query)
            raw_req_task = (query.get("task") or [default_task])[-1].strip()
            if len(raw_req_task) > 128 or any(ord(c) < 32 for c in raw_req_task):
                self._send_json(400, {"ok": False, "error": "bad_task_param"})
                return
            req_task = normalize_upstream_task_query(raw_req_task)
            suffix = f"?task={urllib.parse.quote(req_task, safe='')}" if req_task else ""

            if path in ("/api/board/snapshot", "/api/needs-you"):
                if not self._check_ui_token():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                snap_code, snap_body = _fetch_upstream(
                    validated_base, f"/api/board/snapshot{suffix}", upstream_token)
                if snap_code != 200 or snap_body.get("ok") is False:
                    self._send_json(snap_code if snap_code >= 400 else 503,
                                    {"ok": False, "error": snap_body.get("error", "snapshot_failed")})
                    return
                needs_code, needs_body = _fetch_upstream(
                    validated_base, f"/api/needs-you{suffix}", upstream_token)
                if needs_code == 404:
                    if path == "/api/needs-you":
                        self._send_json(404, {"ok": False, "error": "not_found"})
                        return
                    needs_payload: dict[str, Any] = {"items": []}
                elif needs_code != 200 or needs_body.get("ok") is False:
                    self._send_json(needs_code if needs_code >= 400 else 503,
                                    {"ok": False, "error": needs_body.get("error", "needs_failed")})
                    return
                else:
                    needs_payload = needs_body
                try:
                    with cache_lock:
                        adapted_snap, adapted_needs = adapt_snapshot_and_needs(
                            snap_body, needs_payload, requested_task=req_task,
                            task_ref_cache=task_ref_cache,
                        )
                except Exception:
                    self._send_json(502, {"ok": False, "error": "bad_upstream_payload"})
                    return
                self._send_json(200, adapted_snap if path == "/api/board/snapshot" else adapted_needs)
                return

            rel = "index.html" if path == "/" else path.lstrip("/")
            if rel in STATIC_FILES:
                target = (TEAMUP_DIR / rel).resolve()
                if target.is_file() and target.parent == TEAMUP_DIR.resolve():
                    self._send_bytes(200, target.read_bytes(), STATIC_FILES[rel])
                    return
            self._send_bytes(404, b"not found", "text/plain; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802
            self._handle_read()

        def do_HEAD(self) -> None:  # noqa: N802
            self._handle_read()

        def _reject_write(self) -> None:
            self._send_json(
                405,
                {"ok": False, "error": "read-only Team up window: GET/HEAD only"},
                extra_headers={"Allow": "GET, HEAD"},
            )

        def __getattr__(self, name: str):
            if name.startswith("do_") and name not in ("do_GET", "do_HEAD"):
                return self._reject_write
            raise AttributeError(name)

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Team up v2.4.0 只读控制台代理")
    parser.add_argument("--board-url", default="http://127.0.0.1:8765")
    parser.add_argument("--token", default=os.environ.get("TRISESSION_BOARD_TOKEN", ""))
    parser.add_argument(
        "--ui-token",
        default=os.environ.get("TEAMUP_UI_TOKEN", ""),
        help="可选前端鉴权令牌（仅用于支持注入 X-Board-Token 请求头的受控客户端）",
    )
    parser.add_argument("--task", default="")
    parser.add_argument("--port", type=int, default=8768)
    args = parser.parse_args(argv)
    if not args.token:
        parser.error("需要通过 --token 或 TRISESSION_BOARD_TOKEN 提供受控看板令牌")
    server = _ExclusiveLoopbackServer(
        ("127.0.0.1", args.port),
        make_handler(args.board_url, args.token, default_task=args.task, ui_token=args.ui_token),
    )
    server.daemon_threads = True
    print(f"Team up v2.4 只读控制台: http://127.0.0.1:{server.server_address[1]}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
