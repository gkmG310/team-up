"""Ops, auth, remote-access, project, host, quota, MCP, and telemetry HTTP routes for TeamUpRequestHandler."""
from __future__ import annotations

from datetime import datetime, timezone
import gzip
import inspect
import json
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import unquote
import uuid

from .store import StoreError


def _srv():
    mod = sys.modules.get("teamupd.server")
    if mod is not None:
        return mod
    from . import server as _mod
    return _mod


class ServerOpsRoutesMixin:
    """Mixin providing ops/auth/project/host/quota/telemetry route handlers for TeamUpRequestHandler."""

    def _dispatch_get_ops_routes(self, path: str, qs: dict[str, list[str]], *, is_cli: bool) -> bool:
        q1 = lambda k, d="": (qs.get(k) or [d])[0]

        if path == "/api/auth/status":
            is_rem = self._is_remote()
            authenticated = (not is_rem) or self.app.remote_access.validate_session(
                self.headers.get("Cookie") or ""
            )
            full_st = self.app.remote_access.redacted_status()
            if is_rem and not authenticated:
                self._send_json({
                    "ok": True,
                    "isRemote": True,
                    "authenticated": False,
                    "enabled": bool(full_st.get("enabled")),
                    "hasPin": bool(full_st.get("hasPin")),
                    "lockedOut": bool(full_st.get("lockedOut")),
                }, close=is_cli)
                return True
            self._send_json({
                "ok": True,
                "isRemote": is_rem,
                "authenticated": authenticated,
                **full_st,
            }, close=is_cli)
            return True

        if path == "/api/ops/remote-access":
            self._send_json({
                "ok": True,
                **self.app.remote_access.redacted_status(),
                "lanEnabled": self.app.remote_access.lan_enabled,
                "lanHosts": self.app.remote_access.lan_hosts,
            }, close=is_cli)
            return True

        if path == "/api/ops/lan-access":
            if self._is_remote() or self.client_address[0] not in ("127.0.0.1", "::1"):
                self._send_json({"ok": False, "code": "remote_admin_denied"}, status=403, close=True)
                return True
            summary = self._lan_access_summary()
            st = self.app.remote_access.redacted_status()
            self._send_json({
                "ok": True,
                **summary,
                "hasPin": bool(st.get("hasPin")),
                "activeSessionCount": int(st.get("activeSessionCount") or 0),
                "lockedOut": bool(st.get("lockedOut")),
                "deviceGeneration": int(st.get("deviceGeneration") or 1),
            }, close=is_cli)
            return True

        if path == "/api/ops/credential-dialog":
            receipts = qs.get("receipt")
            if set(qs) != {"receipt"} or not isinstance(receipts, list) or len(receipts) != 1:
                self._send_json(
                    {"ok": False, "code": "bad_credential_dialog_request"},
                    status=400,
                    close=True,
                )
                return True
            status, payload = self.app.kimi_renewal.handle_get(receipts[0])
            self._send_json(payload, status=status, close=is_cli or status in (400, 413))
            return True

        if path == "/snapshot.js":
            snap = self.app.build_snapshot(q1("task_ref"))
            meta = {
                "deploymentId": _srv().DEPLOYMENT_ID,
                "version": _srv().VERSION,
                "serverEpoch": self.app.server_epoch,
                "online": True,
                "stale": False,
                "source": "live",
            }
            body = (
                f"window.SANYUAN_WINDOW_META = {json.dumps(meta, ensure_ascii=False)};\n"
                f"window.SANYUAN_SAMPLE = {json.dumps(snap, ensure_ascii=False)};\n"
            ).encode("utf-8")
            raw_len = len(body)
            use_gzip = False
            if raw_len >= 512 and _srv()._accepts_gzip(", ".join(self.headers.get_all("Accept-Encoding") or [])):
                gz = gzip.compress(body, compresslevel=6)
                if len(gz) < len(body):
                    body = gz
                    use_gzip = True
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if raw_len >= 512:
                self.send_header("Vary", "Accept-Encoding")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            self.wfile.write(body)
            return True

        if path == "/api/ops/worker-protocol":
            try:
                custom_workers, warnings = _srv().load_custom_pull_workers()
            except Exception as exc:
                custom_workers, warnings = {}, [str(exc)[:200]]
            self._send_json({
                "ok": True,
                "spec": _srv().export_worker_protocol_spec(),
                "customPullWorkers": custom_workers,
                "warnings": _srv()._sanitize_worker_protocol_warnings(
                    warnings,
                    is_remote=self._is_remote(),
                    local_roots=(
                        Path.home(),
                        self.app.data_root,
                        self.app.repo_root,
                        Path(self.app.store.db_path).parent,
                    ),
                ),
            }, close=is_cli)
            return True

        if path == "/api/ops/diagnostics":
            diagnostics = self.app.diagnostics.snapshot()
            self._send_json({"ok": True, "diagnostics": diagnostics, **diagnostics}, close=is_cli)
            return True

        if path == "/api/ops/rewire-status":
            total = len(self._active_roles())
            self._send_json({
                "ok": True,
                "summary": {"synced": total, "total": total, "drifted": 0, "missing": 0},
                "message": f"v{_srv().VERSION} 本地直连，无需重接线",
            }, close=is_cli)
            return True

        if path == "/api/ops/upgrade-status":
            self._send_json(self.app.get_upgrade_status(), close=is_cli)
            return True

        if path == "/api/snapshot":
            snap = self.app.build_snapshot(q1("task_ref"))
            self._send_json({
                **snap,
                "snapshot": snap,
            }, close=is_cli)
            return True

        if path == "/api/projects":
            inc = q1("include_archived", "0").strip().lower() in ("1", "true", "yes")
            raw_del = self.app.store.get_setting("deleted_draft_discussions", []) or []
            deleted_drafts = [str(x) for x in raw_del if isinstance(x, str) and x.strip()]
            self._send_json({
                "ok": True,
                "projects": self.app.store.list_projects(include_archived=inc),
                "taskStates": self.app.store.task_states_map(include_archived=True),
                "deletedDraftDiscussions": deleted_drafts,
            }, close=is_cli)
            return True

        if path == "/api/projects/readonly-mounts":
            pid = q1("project_id")
            proj = self.app.store.get_project(pid)
            if not proj or proj.get("deleted"):
                raise StoreError("project_not_found", f"项目不存在: {pid}", status=404)
            self._send_json({"ok": True, "projectId": pid, "readonlyMounts": proj["readonlyMounts"]}, close=is_cli)
            return True

        m_memory = re.fullmatch(r"/api/projects/([^/]+)/memory", path)

        if m_memory:
            pid = unquote(m_memory.group(1))
            try:
                pid = _srv()._validate_memory_project_id(pid)
            except ValueError as exc:
                raise StoreError("invalid_project_id", str(exc)[:200], status=400) from exc
            include_invalidated = q1("include_invalidated", "0").strip().lower() in ("1", "true", "yes")
            mem_db = Path(self.app.store.db_path).parent / "project-memory.sqlite3"
            if not mem_db.is_file():
                # Zero-disk read: never create the SQLite file/WAL on a read-only list (sandbox-safe).
                self._send_json({"ok": True, "projectId": pid, "items": []}, close=is_cli)
                return True
            try:
                items = self.app.memory_store.list_memories(
                    pid, include_invalidated=include_invalidated
                )
            except ValueError as exc:
                raise StoreError("invalid_project_id", str(exc)[:200], status=400) from exc
            self._send_json({"ok": True, "projectId": pid, "items": items}, close=is_cli)
            return True

        if path == "/api/drafts/pending":
            pid = q1("project_id")
            runs = [r for r in self.app.store.list_runs(archived=False, project_id=pid) if r["phase"] == "pending_approval"]
            drafts = [{"requestId": r["startRequestId"], "taskRef": r["taskRef"], "title": r["title"]} for r in runs]
            self._send_json({"ok": True, "drafts": drafts, "count": len(drafts), "serverEpoch": self.app.server_epoch}, close=is_cli)
            return True

        if path == "/api/drafts/status":
            req_id = q1("request_id")
            detail = self.app.store.get_run_detail(req_id)
            if not detail:
                with self.app._inflight_propose_lock:
                    has_inflight = bool(self.app._inflight_propose.get(req_id))
                if has_inflight:
                    self._send_json({
                        "ok": True,
                        "requestId": req_id,
                        "state": "submitting",
                        "inFlight": True,
                        "taskId": "",
                        "taskRef": "",
                        "taskAccepted": False,
                        "taskCancelled": False,
                    }, close=is_cli)
                    return True
                raise StoreError("draft_not_found", f"未找到请求: {req_id}", status=404)
            self._send_json({
                "ok": True,
                "requestId": detail["startRequestId"],
                "state": detail["startState"],
                "taskId": detail["taskRef"],
                "taskRef": detail["taskRef"],
                "taskAccepted": detail["status"] == "accepted",
                "taskCancelled": detail["status"] == "cancelled",
            }, close=is_cli)
            return True

        if path == "/api/mcp/worker/cards":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            role = q1("role", "kimiwork") or "kimiwork"
            self._send_json(self.app.mcp_leases.list_cards(role), close=is_cli)
            return True

        if path == "/api/quota-pools":
            data = self.app.quota_bridge.get_quota_pools(force_refresh=False)
            data["serverEpoch"] = self.app.server_epoch
            peek = getattr(self.app.kimi_renewal, "peek_status", None)
            renewal = peek() if callable(peek) else None
            if renewal:
                data["kimiRenewal"] = renewal
            self._send_json(data, close=is_cli)
            return True

        if path == "/api/quotas":
            self._send_json({"ok": True, "quotas": {}, "dbAvailable": False, "source": "v030"}, close=is_cli)
            return True

        if path == "/api/providers":
            self._send_json({"ok": True, "roles": {}, "pendingSwitches": [], "dbAvailable": False}, close=is_cli)
            return True

        if path == "/api/models":
            defaults = self.app.store.get_setting("model_defaults", {}) or {}
            force = str((query.get("refresh") or query.get("force") or [""])[0]).strip().lower() in ("1", "true", "yes")
            if force:
                data = self.app.quota_bridge.get_models(force_refresh=True, defaults=defaults)
            else:
                try:
                    data = self.app.quota_bridge.get_models(force_refresh=False, defaults=defaults, cold_wait_sec=0.5)
                except TypeError:
                    data = self.app.quota_bridge.get_models(force_refresh=False, defaults=defaults)
            data["serverEpoch"] = self.app.server_epoch
            self._send_json(data, close=is_cli)
            return True

        if path == "/api/telemetry/baseline":
            baseline_at = str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            self._send_json({"ok": True, "baselineAt": baseline_at or None}, close=is_cli)
            return True

        if path == "/api/hosts":
            clis = self.app.scheduler.clis()
            try:
                rel_7d = self.app.store.role_recent_reliability(window_days=7, use_cache=False)
            except Exception:
                rel_7d = {}
            cat = _srv().get_registry().hosts_catalog(clis=clis, reliability=rel_7d)
            q_prov = self.app.quota_bridge.provider_status() if hasattr(self.app.quota_bridge, "provider_status") else {"name": "none", "available": False, "degraded": True}
            self._send_json({
                "ok": True,
                **cat,
                "quotaProvider": q_prov,
                "serverEpoch": self.app.server_epoch,
            }, close=is_cli)
            return True

        if path == "/api/hosts/mode":
            self._send_json({"ok": True, "roles": self._build_host_modes_map()}, close=is_cli)
            return True

        if path == "/api/approvals/history":
            items = self.app.store.list_approvals(
                limit=self._parse_int_param(q1("limit", "30"), 30, min_val=1, max_val=50),
                outcome=q1("outcome", "all"),
                project_id=q1("project_id"),
                task_ref=q1("task_ref") if is_cli else "",
            )
            self._send_json({"ok": True, "items": items, "total": len(items), "truncated": False}, close=is_cli)
            return True

        if path == "/api/telemetry/summary":
            window_hours = self._parse_int_param(q1("window_hours", "168"), 168, min_val=1, max_val=2160)
            ignore_baseline = q1("ignore_baseline", "0") in ("1", "true", "yes")
            baseline_at = "" if ignore_baseline else str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            wm_fn = getattr(self.app, "_telemetry_db_watermark", None)
            watermark = wm_fn() if callable(wm_fn) else (0, 0, 0, 0)
            cache_key = (window_hours, baseline_at, watermark)
            now_mono = time.monotonic()
            cached_payload: dict[str, Any] | None = None
            with self.app._telemetry_summary_cache_lock:
                start_gen = getattr(self.app, "_telemetry_summary_cache_gen", 0)
                hit = self.app._telemetry_summary_cache.get(cache_key)
                if hit is not None and (now_mono - hit[0]) < self.app._telemetry_summary_cache_ttl_sec:
                    cached_payload = hit[1]
            if cached_payload is not None:
                self._send_json(cached_payload, close=is_cli)
                return True
            summary = _srv().build_telemetry_summary(
                self.app.store.db_path,
                window_hours=window_hours,
                since_ts=baseline_at or None,
            )
            payload = {
                "ok": True,
                "summary": summary,
                "breakpoints": summary["breakpoints"],
                "hostReliability": summary["hostReliability"],
                "unitCost": self._unit_cost_summary(window_hours, baseline_at or None),
            }
            with self.app._telemetry_summary_cache_lock:
                if getattr(self.app, "_telemetry_summary_cache_gen", 0) == start_gen:
                    cache = self.app._telemetry_summary_cache
                    if cache_key not in cache and len(cache) >= 16:
                        cache.pop(next(iter(cache)), None)
                    cache[cache_key] = (now_mono, payload)
            self._send_json(payload, close=is_cli)
            return True

        if path == "/api/telemetry/unit-cost":
            window_hours = self._parse_int_param(q1("window_hours", "168"), 168, min_val=1, max_val=2160)
            ignore_baseline = q1("ignore_baseline", "0") in ("1", "true", "yes")
            baseline_at = "" if ignore_baseline else str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            unit_cost = self._unit_cost_summary(window_hours, baseline_at or None)
            self._send_json({
                "ok": True,
                "windowHours": window_hours,
                "unitCost": unit_cost,
                "serverEpoch": self.app.server_epoch,
            }, close=is_cli)
            return True

        if path == "/api/telemetry/usage":
            window_hours = self._parse_int_param(q1("window_hours", "168"), 168, min_val=1, max_val=2160)
            ignore_baseline = q1("ignore_baseline", "0") in ("1", "true", "yes")
            baseline_at = "" if ignore_baseline else str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            task_ref_q = q1("task_ref", "") or q1("taskRef", "")
            ledger = _srv().build_usage_ledger(
                self.app.store.db_path,
                window_hours=window_hours,
                task_ref=task_ref_q,
                since_ts=baseline_at or None,
            )
            self._send_json({"ok": True, "usage": ledger, "serverEpoch": self.app.server_epoch}, close=is_cli)
            return True

        if path == "/api/telemetry/report":
            window_hours = self._parse_int_param(q1("window_hours", "168"), 168, min_val=1, max_val=2160)
            ignore_baseline = q1("ignore_baseline", "0") in ("1", "true", "yes")
            baseline_at = "" if ignore_baseline else str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            markdown = _srv().render_telemetry_report(
                self.app.store.db_path,
                window_hours=window_hours,
                since_ts=baseline_at or None,
            )
            self._send_json({"ok": True, "markdown": markdown}, close=is_cli)
            return True

        if path == "/api/events":
            since = self._parse_int_param(q1("since", "0"), 0, min_val=0)
            pid = q1("project_id")
            if q1("stream") in ("1", "true"):
                self._handle_sse(since, pid)
                return True
            events, latest, page_cursor, has_more = self.app.store.list_events_page(since=since, project_id=pid)
            if since == 0 and events:
                events = [{**ev, "replayed": True} for ev in events]
            self._send_json({
                "ok": True,
                "events": events,
                "cursor": page_cursor,
                "fellBehind": False,
                "latestSeq": latest,
                "hasMore": has_more,
                "discussionStates": self.app.store.list_discussion_states(project_id=pid),
                "serverEpoch": self.app.server_epoch,
            }, close=is_cli)
            return True

        return False

    def _dispatch_post_ops_routes(self, path: str, body: dict[str, Any], *, is_cli: bool) -> bool:
        m_memory_invalidate = re.fullmatch(r"/api/projects/([^/]+)/memory/([^/]+)/invalidate", path)

        if m_memory_invalidate:
            pid_raw = unquote(m_memory_invalidate.group(1))
            memory_id = unquote(m_memory_invalidate.group(2))
            reason = str(body.get("reason") or "manual")
            try:
                pid = _srv()._validate_memory_project_id(pid_raw)
            except ValueError as exc:
                raise StoreError("invalid_project_id", str(exc)[:200], status=400) from exc
            mem_store = self.app.memory_store
            try:
                supports_project_scope = False
                try:
                    params = inspect.signature(mem_store.invalidate_memory).parameters
                    supports_project_scope = "project_id" in params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                    )
                except (TypeError, ValueError):
                    supports_project_scope = True
                if supports_project_scope:
                    invalidated = bool(
                        mem_store.invalidate_memory(memory_id, reason=reason, project_id=pid)
                    )
                else:
                    owned = any(
                        str(item.get("memory_id") or "") == memory_id
                        for item in mem_store.list_memories(
                            pid, include_invalidated=True, limit=500
                        )
                    )
                    invalidated = (
                        bool(mem_store.invalidate_memory(memory_id, reason=reason))
                        if owned else False
                    )
            except ValueError as exc:
                raise StoreError("invalid_memory_request", str(exc)[:200], status=400) from exc
            self._send_json({
                "ok": True,
                "invalidated": invalidated,
                "memoryId": memory_id,
            }, close=is_cli)
            return True

        if path == "/api/auth/pair":
            pin = str(body.get("pin") or "")
            ver = self.app.remote_access.verify_pin(pin)
            if not ver.get("ok"):
                self._send_json(
                    {
                        "ok": False,
                        "code": str(ver.get("reason") or "invalid_pin"),
                        "retryAfter": int(ver.get("retryAfter") or 0),
                    },
                    status=int(ver.get("status") or 403),
                    close=True,
                )
                return True
            is_https = self._is_https_request()
            _tok, cookie_hdr = self.app.remote_access.create_session(
                self.headers.get("User-Agent") or "",
                is_https=is_https,
                replace_cookie="; ".join(self.headers.get_all("Cookie") or []),
                dedupe_user_agent=True,
            )
            self._send_json(
                {
                    "ok": True,
                    "authenticated": True,
                    **self.app.remote_access.redacted_status(),
                },
                extra_headers=[("Set-Cookie", cookie_hdr)],
                close=is_cli,
            )
            return True

        if path == "/api/auth/logout":
            self.app.remote_access.revoke_session("; ".join(self.headers.get_all("Cookie") or []))
            self.app.broadcaster.notify_live_progress()
            clear_hdr = f"{_srv().REMOTE_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
            if self._is_https_request():
                clear_hdr += "; Secure"
            self._send_json(
                {"ok": True, "authenticated": False},
                extra_headers=[("Set-Cookie", clear_hdr)],
                close=is_cli,
            )
            return True

        if path in (
            "/api/mcp/worker/wait",
            "/api/mcp/worker/claim",
            "/api/mcp/worker/heartbeat",
            "/api/mcp/worker/submit",
            "/api/mcp/worker/release",
            "/api/mcp/worker/fs/list",
            "/api/mcp/worker/fs/read",
            "/api/mcp/worker/fs/read-batch",
            "/api/mcp/worker/fs/edit",
            "/api/mcp/worker/verify",
        ):
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            role = str(body.get("role") or body.get("workerRole") or "kimiwork").strip().lower()
            if path == "/api/mcp/worker/wait":
                timeout_raw = body.get("timeoutSec", body.get("timeoutSeconds", body.get("timeout", 300)))
                auto_claim = _srv()._parse_optional_bool(
                    body, ("autoClaim", "auto_claim"), default=True, field_name="autoClaim",
                )
                self._teamup_is_stream = True
                payload = self.app.mcp_leases.wait_for_card(
                    role,
                    timeout_sec=timeout_raw,
                    auto_claim=auto_claim,
                )
                self._send_json(payload, close=is_cli)
                return True
            if path == "/api/mcp/worker/claim":
                lease_sec = body.get("leaseSec", body.get("lease_sec", body.get("leaseSeconds", 1800)))
                payload = self.app.mcp_leases.claim_next(role, lease_sec=lease_sec)
                self._send_json(payload, close=is_cli)
                return True
            dispatch_id = str(body.get("dispatchId") or body.get("dispatch_id") or "").strip()
            if path == "/api/mcp/worker/fs/list":
                payload = self.app.mcp_leases.list_workspace_files(
                    dispatch_id,
                    role=role,
                    subdir=str(body.get("subdir") or ""),
                    max_entries=body.get("maxEntries", body.get("max_entries", 200)),
                )
                self._send_json(payload, close=is_cli)
                return True
            if path == "/api/mcp/worker/fs/read":
                payload = self.app.mcp_leases.read_workspace_file(
                    dispatch_id,
                    role=role,
                    path=str(body.get("path") or ""),
                    start_line=body.get("startLine", body.get("start_line", 1)),
                    end_line=body.get("endLine", body.get("end_line", 400)),
                )
                self._send_json(payload, close=is_cli)
                return True
            if path == "/api/mcp/worker/fs/read-batch":
                batch_reader = getattr(self.app.mcp_leases, "read_workspace_files_batch", None)
                if not callable(batch_reader):
                    self._send_json({
                        "ok": False,
                        "code": "read_batch_not_implemented",
                        "error": "批量只读接口尚未启用",
                    }, status=501, close=is_cli)
                    return True
                payload = batch_reader(dispatch_id, role=role, items=body.get("items"))
                self._send_json(payload, close=is_cli)
                return True
            if path == "/api/mcp/worker/fs/edit":
                raw_path = body.get("path") if "path" in body else None
                raw_mode = body.get("mode") if "mode" in body else "replace"
                raw_target = body.get("target") if "target" in body else None
                raw_replacement = body.get("replacement") if "replacement" in body else None
                raw_content = body.get("content") if "content" in body else None
                if "expectedCount" in body:
                    raw_exp = body.get("expectedCount")
                elif "expected_count" in body:
                    raw_exp = body.get("expected_count")
                else:
                    raw_exp = 1
                extra_edit_kwargs: dict[str, Any] = {}
                if "expectedHash" in body or "expected_hash" in body:
                    extra_edit_kwargs["expected_hash"] = (
                        body.get("expectedHash") if "expectedHash" in body else body.get("expected_hash")
                    )
                if "operationId" in body or "operation_id" in body:
                    extra_edit_kwargs["operation_id"] = (
                        body.get("operationId") if "operationId" in body else body.get("operation_id")
                    )
                payload = self.app.mcp_leases.edit_workspace_file(
                    dispatch_id,
                    role=role,
                    path=raw_path,  # type: ignore[arg-type]
                    mode=raw_mode,  # type: ignore[arg-type]
                    target=raw_target,
                    replacement=raw_replacement,
                    content=raw_content,
                    expected_count=raw_exp,  # type: ignore[arg-type]
                    **extra_edit_kwargs,
                )
                self._send_json(payload, close=is_cli)
                return True
            if path == "/api/mcp/worker/verify":
                payload = self.app.mcp_leases.run_workspace_verify(
                    dispatch_id,
                    role=role,
                )
                self._send_json(payload, close=is_cli)
                return True
            if path == "/api/mcp/worker/heartbeat":
                extend_sec = body.get("extendSec", body.get("extend_sec", 600))
                payload = self.app.mcp_leases.heartbeat(
                    dispatch_id,
                    role=role,
                    message=str(body.get("message") or ""),
                    extend_sec=extend_sec,
                )
                self._send_json(payload, close=is_cli)
                return True
            if path == "/api/mcp/worker/submit":
                passed = _srv()._parse_optional_bool(body, ("passed",), default=True, field_name="passed")
                model_arg = _srv().sanitize_mcp_model(body.get("model"))
                usage_arg = _srv().parse_mcp_usage(body.get("usage"))
                payload = self.app.mcp_leases.submit(
                    dispatch_id,
                    role=role,
                    summary=str(body.get("summary") or ""),
                    passed=passed,
                    reason=str(body.get("reason") or ""),
                    model=model_arg,
                    usage=usage_arg,
                )
                self._send_json(payload, close=is_cli)
                return True
            payload = self.app.mcp_leases.release(
                dispatch_id,
                role=role,
                reason=str(body.get("reason") or ""),
            )
            self._send_json(payload, close=is_cli)
            return True

        if path == "/api/ops/drain":
            status, payload, post_send = self.app._prepare_drain_request(body)
            try:
                self._send_json(payload, status=status, close=is_cli or status in (400, 409, 413))
            finally:
                if post_send is not None:
                    post_send()
            return True

        if path == "/api/ops/reload-accept":
            status, payload = self.app.handle_reload_accept(body)
            self._send_json(payload, status=status, close=is_cli or status in (400, 409, 413))
            return True

        if path == "/api/projects":
            proj = self.app.store.create_project(
                name=body.get("name", ""),
                workspace_path=body.get("workspace_path") or body.get("workspace") or "",
                repo_branch=body.get("repo_branch") or "main",
                project_id=body.get("project_id") or "",
                readonly_mounts=body.get("readonlyMounts") or [],
            )
            self._send_json({"ok": True, "project": proj, "scope": "workbench_project", "repositoryCheck": "at_dispatch"}, status=201, close=is_cli)
            return True

        if path == "/api/projects/rename":
            proj = self.app.store.rename_project(str(body.get("project_id") or ""), str(body.get("name") or ""))
            self._send_json({"ok": True, "project": proj}, close=is_cli)
            return True

        if path in ("/api/projects/delete", "/api/projects/archive", "/api/projects/unarchive"):
            raw_pid = body.get("project_id")
            if not isinstance(raw_pid, str) or not raw_pid.strip():
                raise StoreError("invalid_project_id", "project_id 必须是非空字符串", status=400)
            if path == "/api/projects/delete":
                proj = self.app.store.delete_project(raw_pid)
            elif path == "/api/projects/archive":
                proj = self.app.store.archive_project(raw_pid)
            else:
                proj = self.app.store.unarchive_project(raw_pid)
            self._send_json({"ok": True, "project": proj}, close=is_cli)
            return True

        if path == "/api/projects/readonly-mounts":
            pid = str(body.get("project_id") or "")
            mounts = self.app.store.set_project_readonly_mounts(pid, body.get("readonlyMounts") or [])
            self._send_json({"ok": True, "projectId": pid, "readonlyMounts": mounts}, close=is_cli)
            return True

        if path == "/api/cli/profile/import-legacy":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            from .daemon import _find_latest_legacy_workbench_db
            legacy_db = _find_latest_legacy_workbench_db()
            imported = self.app.store.import_legacy_workbench(legacy_db) if legacy_db else {"projects": 0, "tasks": 0, "messages": 0, "models": 0}
            self._send_json({"ok": True, "source": str(legacy_db) if legacy_db else "", "imported": imported}, close=is_cli)
            return True

        if path == "/api/ops/credential-dialog":
            with self.app._drain_reload_lock:
                if self.app.scheduler.is_draining() or self.app._upgrade_state == "reloading":
                    self._send_json(
                        {
                            "ok": False,
                            "code": "daemon_draining",
                            "error": "守护进程正在排空换版，暂不接受新的凭据续期",
                        },
                        status=409,
                        close=is_cli,
                    )
                    return True
                self.app._kimi_admitted_ops += 1
            try:
                pool = None
                rejected_401_digest: str | None = None
                if (
                    isinstance(body, dict)
                    and str(body.get("role") or "").strip().lower() == "kimicode"
                    and body.get("mode", "renew") == "renew"
                    and isinstance(body.get("poolId"), str)
                ):
                    try:
                        peek_snap_fn = getattr(self.app.quota_bridge, "peek_cached_quota_snapshot", None)
                        if callable(peek_snap_fn):
                            snap, snap_meta = peek_snap_fn()
                        else:
                            peek_fn = getattr(self.app.quota_bridge, "peek_cached_quota_pools", None)
                            snap = peek_fn() if callable(peek_fn) else self.app.quota_bridge.get_quota_pools(force_refresh=False)
                            snap_meta = {}
                        cache_meta = snap.get("cache") if isinstance(snap, dict) and isinstance(snap.get("cache"), dict) else {}
                        if not cache_meta.get("stale"):
                            pools = snap.get("pools") if isinstance(snap, dict) else None
                            candidate = pools.get(body.get("poolId")) if isinstance(pools, dict) else None
                            if isinstance(candidate, dict):
                                pool = candidate
                                raw_digest = snap_meta.get("kimi_401_digest") if isinstance(snap_meta, dict) else None
                                if isinstance(raw_digest, str):
                                    rejected_401_digest = raw_digest
                    except Exception:
                        pool = None
                        rejected_401_digest = None
                status, payload = self.app.kimi_renewal.handle_post(
                    body,
                    current_pool=pool,
                    rejected_401_digest=rejected_401_digest,
                )
                self._send_json(payload, status=status, close=is_cli or status in (400, 413))
                return True
            finally:
                with self.app._drain_reload_lock:
                    self.app._kimi_admitted_ops -= 1

        if path == "/api/quota-pools/refresh":
            roles = body.get("roles") if isinstance(body.get("roles"), list) else None
            # Keep full pool map in response so excluding kimicode from auto-renew never removes the Kimi card from UI.
            read_meta_fn = getattr(self.app.quota_bridge, "get_quota_pools_with_meta", None)
            if callable(read_meta_fn):
                data, refresh_meta = read_meta_fn(force_refresh=True)
            else:
                data = self.app.quota_bridge.get_quota_pools(force_refresh=True)
                refresh_meta = {}
            superseded = bool(isinstance(refresh_meta, dict) and refresh_meta.get("superseded"))
            include_kimi = (roles is None) or ("kimicode" in {str(r).strip().lower() for r in roles})
            obs_check = None
            obs_guard = None
            obs_gen = refresh_meta.get("cache_gen") if isinstance(refresh_meta, dict) else None
            obs_seq = refresh_meta.get("published_seq") if isinstance(refresh_meta, dict) else None
            is_curr_fn = getattr(self.app.quota_bridge, "is_quota_observation_current", None)
            guard_fn = getattr(self.app.quota_bridge, "quota_observation_guard", None)
            if callable(is_curr_fn) and isinstance(obs_gen, int) and isinstance(obs_seq, int):
                obs_check = lambda g=obs_gen, s=obs_seq: bool(is_curr_fn(g, s))
            if callable(guard_fn) and isinstance(obs_gen, int) and isinstance(obs_seq, int):
                obs_guard = lambda g=obs_gen, s=obs_seq: guard_fn(g, s)
            if not superseded and include_kimi:
                maybe_auto = getattr(self.app.kimi_renewal, "maybe_auto_renew", None)
                if callable(maybe_auto):
                    drain_lock = getattr(self.app, "_drain_reload_lock", None)
                    admitted_kimi = False
                    if drain_lock is not None:
                        with drain_lock:
                            if not (
                                self.app.scheduler.is_draining()
                                or self.app._upgrade_state == "reloading"
                            ):
                                self.app._kimi_admitted_ops += 1
                                admitted_kimi = True
                    else:
                        admitted_kimi = True
                    if admitted_kimi:
                        try:
                            raw_digest = refresh_meta.get("kimi_401_digest") if isinstance(refresh_meta, dict) else None
                            renewal = maybe_auto(
                                data,
                                rejected_401_digest=raw_digest if isinstance(raw_digest, str) else None,
                                observation_current=obs_check,
                                observation_guard=obs_guard,
                            )
                            if renewal:
                                data["kimiRenewal"] = renewal
                        finally:
                            if drain_lock is not None:
                                with drain_lock:
                                    self.app._kimi_admitted_ops -= 1
            if callable(obs_check) and not obs_check():
                peek_fn = getattr(self.app.quota_bridge, "peek_cached_quota_pools", None)
                newer = peek_fn() if callable(peek_fn) else None
                if isinstance(newer, dict) and newer.get("pools"):
                    data = newer
            data["serverEpoch"] = self.app.server_epoch
            self._send_json(data, close=is_cli)
            return True

        if path == "/api/models/default":
            role = str(body.get("role") or "").strip().lower()
            valid_roles = _srv().get_registry().valid_roles(include_disabled=False)
            if role not in valid_roles:
                raise StoreError("invalid_role", f"不支持的角色: {role}")
            defaults = self.app.store.get_setting("model_defaults", {}) or {}
            model = body.get("model") if "model" in body else body.get("modelId")
            effort = body.get("effort")
            defaults[role] = {"model": model, "effort": effort}
            self.app.store.set_setting("model_defaults", defaults)
            try:
                data = self.app.quota_bridge.get_models(force_refresh=False, defaults=defaults, cold_wait_sec=0.5)
            except TypeError:
                data = self.app.quota_bridge.get_models(force_refresh=False, defaults=defaults)
            self._send_json({"ok": True, "role": role, "modelId": model, "selectedEffort": effort, "roles": data["roles"]}, close=is_cli)
            return True

        if path == "/api/hosts/reload":
            _srv().reload_registry()
            if not getattr(self.app.scheduler, "_custom_clis", False):
                self.app.scheduler.refresh_clis()
            if hasattr(self.app.quota_bridge, "invalidate_cache"):
                self.app.quota_bridge.invalidate_cache()
            if hasattr(self.app.quota_bridge, "prewarm_models_async"):
                self.app.quota_bridge.prewarm_models_async()
            self.app.scheduler.wake()
            clis = self.app.scheduler.clis()
            try:
                rel_7d = self.app.store.role_recent_reliability(window_days=7, use_cache=False)
            except Exception:
                rel_7d = {}
            cat = _srv().get_registry().hosts_catalog(clis=clis, reliability=rel_7d)
            q_prov = self.app.quota_bridge.provider_status() if hasattr(self.app.quota_bridge, "provider_status") else {"name": "none", "available": False, "degraded": True}
            self._send_json({
                "ok": True,
                **cat,
                "quotaProvider": q_prov,
                "serverEpoch": self.app.server_epoch,
            }, close=is_cli)
            return True

        if path == "/api/telemetry/baseline":
            action = str(body.get("action") or "").strip().lower()
            inv = getattr(self.app, "invalidate_telemetry_summary_cache", None)
            if action == "reset":
                ts = datetime.now(timezone.utc).isoformat()
                self.app.store.set_setting("telemetry_baseline_at", ts)
                if callable(inv):
                    inv()
                else:
                    with self.app._telemetry_summary_cache_lock:
                        self.app._telemetry_summary_cache.clear()
                self._send_json({"ok": True, "baselineAt": ts}, close=is_cli)
                return True
            if action == "clear":
                self.app.store.set_setting("telemetry_baseline_at", "")
                if callable(inv):
                    inv()
                else:
                    with self.app._telemetry_summary_cache_lock:
                        self.app._telemetry_summary_cache.clear()
                self._send_json({"ok": True, "baselineAt": None}, close=is_cli)
                return True
            raise StoreError("invalid_baseline_action", "仅支持 reset 或 clear", status=400)

        if path == "/api/hosts/mode":
            role = str(body.get("role") or "").strip().lower()
            mode = str(body.get("mode") or "cli").strip().lower()
            valid_roles = self._active_roles()
            if role not in valid_roles or mode not in ("cli", "desktop"):
                raise StoreError("invalid_host_mode", "无效的角色或模式")
            if mode == "desktop":
                raise StoreError(
                    "desktop_mode_unsupported",
                    f"v{_srv().VERSION} 统一使用 CLI 引擎，暂不支持切换为桌面端执行模式",
                    status=400,
                )
            modes = self.app.store.get_setting("host_modes", {}) or {}
            modes[role] = mode
            self.app.store.set_setting("host_modes", modes)
            self._send_json({"ok": True, "role": role, "mode": mode, "roles": self._build_host_modes_map()}, close=is_cli)
            return True

        if path == "/api/policy/request":
            target = str(body.get("target_policy") or "auto").strip().lower()
            if target == "default":
                target = "auto"
            if target not in ("auto", "strict", "turbo"):
                raise StoreError("invalid_policy", f"无效的审批策略: {target}")
            self.app.store.set_setting("approval_policy", target)
            req_id = f"adminreq-{uuid.uuid4().hex}"
            self.app.store.record_admin_approval(
                request_id=req_id,
                kind="policy",
                title=f"审批策略切换为 {target}",
                summary=str(body.get("reason") or f"策略切换: {target}"),
                payload={"targetPolicy": target},
            )
            self._send_json({
                "ok": True,
                "requestId": req_id,
                "state": "applied",
                "applied": True,
                "status": "applied",
                "targetPolicy": target,
                "target_policy": target,
                "requiresHighIl": False,
            }, close=is_cli)
            return True

        if path == "/api/lead/controller/request":
            target = str(body.get("target_role") or "codex").strip().lower()
            allowed_leads = self._allowed_leads()
            if target not in allowed_leads:
                raise StoreError("invalid_controller", f"无效或已禁用的主控角色: {target}")
            self.app.store.set_setting("control_role", target)
            req_id = f"adminreq-{uuid.uuid4().hex}"
            self.app.store.record_admin_approval(
                request_id=req_id,
                kind="controller",
                title=f"主控切换为 {target}",
                summary=f"唯一主控端切换为 {target}",
                payload={"targetRole": target},
            )
            self._send_json({"ok": True, "requestId": req_id, "state": "applied", "applied": True, "requiresHighIl": False}, close=is_cli)
            return True

        if path == "/api/telemetry/event":
            try:
                event_id = _srv().record_telemetry_event(self.app.store.db_path, body)
            except ValueError as exc:
                raise StoreError("invalid_telemetry_event", str(exc)[:200]) from exc
            inv = getattr(self.app, "invalidate_telemetry_summary_cache", None)
            if callable(inv):
                inv()
            self._send_json({"ok": True, "id": event_id}, close=is_cli)
            return True

        return False
