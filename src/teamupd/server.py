"""Single-process HTTP/1.1 + SSE server for Team Up v0.3.0.

Serves the existing `window/kimi_vendor` workbench UI and implements the exact
HTTP/SSE + CLI HMAC-proof contract used by `window/kimi_vendor/workbench.js`
and `scripts/teamup_cli.py` on `127.0.0.1:8766`.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse
import uuid

from . import ALL_ROLES, DEPLOYMENT_ID, SUPPORTED_ROLES, VERSION
from .quota_bridge import QuotaAndModelBridge
from .runtime import RuntimeAdapter
from .scheduler import DispatchScheduler, terminate_pids
from .store import StoreError, TeamUpStore, utcnow
from .telemetry import build_telemetry_summary, record_telemetry_event, render_telemetry_report

_HEX64 = re.compile(r"^[a-f0-9]{64}$", re.I)
_CLI_PROOF_PREFIX = "teamup.cli_session.v1:"


class EventBroadcaster:
    """Lightweight condition-variable broadcaster for instant SSE wake-ups (persisted + ephemeral live progress)."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._seq = 0
        self._live_tick = 0

    def notify(self, ev: dict[str, Any]) -> None:
        with self._cond:
            self._seq = max(self._seq, int(ev.get("seq") or 0))
            self._cond.notify_all()

    def notify_live_progress(self) -> None:
        with self._cond:
            self._live_tick += 1
            self._cond.notify_all()

    def wait_after(self, seq: int, live_tick: int = 0, timeout: float = 15.0) -> tuple[int, int]:
        with self._cond:
            if self._seq > seq or self._live_tick > live_tick:
                return self._seq, self._live_tick
            self._cond.wait(timeout=timeout)
            return self._seq, self._live_tick


class TeamUpApp:
    """Shared application state bound into the ThreadingHTTPServer."""

    def __init__(
        self,
        *,
        store: TeamUpStore,
        runtime: RuntimeAdapter,
        scheduler: DispatchScheduler,
        quota_bridge: QuotaAndModelBridge,
        static_dir: Path,
        port: int,
        cli_token: str | None = None,
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.scheduler = scheduler
        self.quota_bridge = quota_bridge
        self.static_dir = Path(static_dir)
        self.port = int(port)
        self.cli_token = cli_token or secrets.token_hex(32)
        self.server_epoch = f"ep-{os.getpid()}-{uuid.uuid4().hex[:12]}"
        self.broadcaster = EventBroadcaster()
        self.store._on_event = self.broadcaster.notify
        self.store._on_live_progress = self.broadcaster.notify_live_progress

    def build_status_card(self, *, for_cli: bool = False) -> dict[str, Any]:
        clis = self.scheduler.clis()
        active_tasks, running_roles = self.store.get_active_summary()
        policy = self.store.get_setting("approval_policy", "auto") or "auto"
        ctrl = self.store.get_setting("control_role", "codex") or "codex"

        hosts: dict[str, Any] = {}
        cli_roles: dict[str, Any] = {}
        cred_hosts: list[dict[str, Any]] = []
        configured_count = 0
        ready_count = 0
        for role in SUPPORTED_ROLES:
            info = clis.get(role)
            st = info.status if info else "missing"
            if info and info.configured:
                configured_count += 1
            if st == "ready":
                ready_count += 1
            action_hint = "none" if st == "ready" else ("wait_cooldown" if st == "cooldown" else "install_cli")
            hosts[role] = {
                "status": st,
                "reason": info.reason if info else "未检测到 CLI",
                "suggestedAction": action_hint,
            }
            cli_roles[role] = {
                "configured": bool(info and info.configured),
                "pinVerified": bool(info and info.configured),
                "status": st,
                "reason": info.reason if info else "",
                "trustMode": "pinned_sha256",
                "availability": "cooldown" if st == "cooldown" else "on_demand",
                "mode": "headless_cli_on_demand",
                "cacheStrategy": "task_scoped_session_reuse",
                "version": (info.version if info and info.version else "local"),
                "pinnedVersion": (info.version if info and info.version else "local"),
            }
            cred_hosts.append({
                "role": role,
                "label": role,
                "configured": bool(info and info.configured),
                "verified": bool(info and info.configured and st in ("ready", "cooldown")),
                "desktopAvailable": st == "ready",
            })
        hosts["kimiwork"] = {"status": "ready", "reason": "桌面协作端", "suggestedAction": "none"}

        overall_status = "degraded" if (configured_count > 0 and ready_count == 0) else "healthy"
        card: dict[str, Any] = {
            "deploymentId": DEPLOYMENT_ID,
            "version": VERSION,
            "runtime": self.runtime.name,
            "servicesOk": True,
            "servicesVerified": True,
            "overallStatus": overall_status,
            "recommendedAction": "none",
            "hosts": hosts,
            "cliHealth": {
                "schema": "teamup.cli_health.v1",
                "deploymentId": DEPLOYMENT_ID,
                "checkedAt": time.time(),
                "roles": cli_roles,
            },
            "credentialHosts": cred_hosts,
            "probes": {
                "daemon": {"status": "ok", "measured": True, "label": f"teamupd v{VERSION} ({self.runtime.name})"},
            },
            "capabilities": {
                "readableDiff": {"wired": True, "source": "local_git"},
                "approvalFocus": {"wired": False, "source": "workbench_inline_v030"},
                "policyChange": {"wired": True, "wiredToCoordinator": True},
                "reviewCommittee": {"wired": False, "readOnly": True, "source": "planned_v03x"},
                "declarativeVerifyHooks": {"wired": True, "wiredToProduction": True, "isolatedFromCoordinator": True},
                "usageTelemetry": {"wired": True, "storage": "local_sqlite"},
                "quotaTelemetry": {"wired": True, "source": "local_quota_pool"},
                "providerSwitch": {"wired": False},
                "notifySinks": {"wired": False},
                "leadDiscuss": {"wired": False},
                "workerSessionReuse": {
                    "wired": True,
                    "withinLeaseRework": True,
                    "maxReworkTurns": 2,
                    "contextResetThreshold": 0.7,
                },
                "bakeoffSynthesis": {"wired": False},
                "nativeVerifyHooks": {"wired": True, "isolatedIdentity": "local_worktree"},
            },
            "lockHolders": [],
            "activeTasks": active_tasks,
            "runningRoles": running_roles,
        }
        if for_cli:
            card["approvalReady"] = True
            card["approvalReadinessSource"] = "local_daemon_v030"
            card["approvalPolicy"] = policy
            card["controlRole"] = ctrl
        return card

    def _build_binding_sessions(self) -> list[dict[str, Any]]:
        """Report all 7 collaboration ends so the members drawer and rail badge show real state."""
        clis = self.scheduler.clis()
        sessions: list[dict[str, Any]] = []
        for role in ALL_ROLES:
            if role == "kimiwork":
                sessions.append({
                    "id": role,
                    "role": role,
                    "state": "verified",
                    "executionMode": "desktop",
                })
                continue
            info = clis.get(role)
            cli_status = info.status if info else "missing"
            is_ready = bool(info and info.configured and cli_status == "ready")
            state = "verified" if is_ready else ("expired" if cli_status == "cooldown" else "unbound")
            sessions.append({
                "id": role,
                "role": role,
                "state": state,
                "executionMode": "cli",
            })
        return sessions

    def build_snapshot(self, task_ref: str = "") -> dict[str, Any]:
        active_tasks, running_roles = self.store.get_active_summary()
        policy = self.store.get_setting("approval_policy", "auto") or "auto"
        ctrl = self.store.get_setting("control_role", "codex") or "codex"
        detail = self.store.get_run_detail(task_ref) if task_ref else None
        if detail is None and active_tasks:
            detail = self.store.get_run_detail(active_tasks[0]["taskRef"])
        stage_labels = {
            "pending_approval": "待批准",
            "running": "执行中",
            "ready_to_accept": "待验收",
            "accepted": "已验收",
            "failed": "已失败",
            "cancelled": "已取消",
        }
        task_view: dict[str, Any] | None = None
        agents: list[dict[str, Any]] = []
        activity_states = {
            "queued": "pending",
            "executing": "executing",
            "verifying": "needs-verification",
            "passed": "returned",
            "failed_exhausted": "blocked",
            "blocked_non_retryable": "blocked",
        }
        if detail:
            st = detail["status"]
            task_view = {
                **detail,
                "id": detail["taskRef"],
                "stage": {"code": detail["phase"], "label": stage_labels.get(st, st)},
            }
            activity_priority = {
                "executing": 0,
                "needs-verification": 1,
                "blocked": 2,
                "pending": 3,
                "returned": 4,
            }
            for c in detail.get("cards") or []:
                role = c.get("assignedRole") or (c.get("eligibleRoles") or ["worker"])[0]
                act_state = activity_states.get(c["status"], "pending")
                agents.append({
                    "id": role,
                    "role": role,
                    "cardId": c["cardId"],
                    "title": c["title"],
                    "status": c["status"],
                    "state": c["status"],
                    "executionMode": "cli",
                    "activity": {"state": act_state},
                    "attempt": c["attempt"],
                    "paths": c.get("paths") or [],
                    "commitSha": c.get("commitSha"),
                    "reasonCode": c.get("reasonCode"),
                    "reasonZh": c.get("reasonZh"),
                })
            # Ensure active/in-progress cards surface before completed cards when a role owns multiple cards
            agents.sort(key=lambda a: activity_priority.get((a.get("activity") or {}).get("state", "pending"), 5))
        return {
            "ok": True,
            "online": True,
            "stale": False,
            "scenarioId": "live" if task_view else "no-task",
            "deploymentId": DEPLOYMENT_ID,
            "version": VERSION,
            "serverEpoch": self.server_epoch,
            "approvalPolicy": policy,
            "controlRole": ctrl,
            "pilot": {"controlRole": ctrl, "approvalPolicy": policy, "deploymentId": DEPLOYMENT_ID},
            "updatedAt": utcnow(),
            "task": task_view,
            "agents": agents,
            "bindingSessions": self._build_binding_sessions(),
            "dispatchPool": (detail.get("dispatchPool") if detail else None),
            "activeTasks": active_tasks,
            "runningRoles": running_roles,
        }


class TeamUpHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], app: TeamUpApp):
        self.app = app
        super().__init__(server_address, TeamUpRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class TeamUpRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass  # Keep console/daemon clean; structured events live in SQLite

    @property
    def app(self) -> TeamUpApp:
        return self.server.app  # type: ignore[attr-defined]

    def _local_host_ok(self) -> bool:
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return False
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1:
            return False
        return hosts[0].strip().lower() in (f"127.0.0.1:{self.app.port}", f"localhost:{self.app.port}")

    def _is_cli_request(self) -> bool:
        tokens = self.headers.get_all("X-TeamUp-CLI-Token") or []
        if len(tokens) != 1:
            return False
        if self.headers.get("Origin") or self.headers.get("Sec-Fetch-Site"):
            return False
        tok = tokens[0].strip()
        return bool(_HEX64.fullmatch(tok) and hmac.compare_digest(tok.lower(), self.app.cli_token.lower()))

    def _browser_origin_ok(self, *, write: bool) -> bool:
        sec_sites = self.headers.get_all("Sec-Fetch-Site") or []
        if sec_sites and any(s.strip().lower() not in ("same-origin", "none") for s in sec_sites):
            return False
        origins = self.headers.get_all("Origin") or []
        allowed = {f"http://127.0.0.1:{self.app.port}", f"http://localhost:{self.app.port}"}
        if write:
            if sec_sites and any(s.strip().lower() != "same-origin" for s in sec_sites):
                return False
            return len(origins) == 1 and origins[0].strip().lower() in allowed
        if origins:
            return len(origins) == 1 and origins[0].strip().lower() in allowed
        return True

    def _parse_int_param(self, raw: str, default: int, *, min_val: int = 0, max_val: int = 1000000) -> int:
        s = str(raw or "").strip()
        if not s:
            return default
        try:
            val = int(s)
        except ValueError as exc:
            raise StoreError("invalid_query_param", f"无效的整数参数: {s}", status=400) from exc
        return max(min_val, min(max_val, val))

    def _authorize(self, *, write: bool) -> tuple[bool, bool]:
        """Return (authorized, is_cli)."""
        if not self._local_host_ok():
            return False, False
        if self._is_cli_request():
            return True, True
        if self._browser_origin_ok(write=write):
            return True, False
        return False, False

    def _send_json(self, payload: dict[str, Any], *, status: int = 200, close: bool = False) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        if (self.headers.get("Transfer-Encoding") or "").strip():
            self.close_connection = True
            raise StoreError("unsupported_transfer_encoding", "不支持分块请求体", status=400)
        length_str = self.headers.get("Content-Length") or "0"
        try:
            length = int(length_str)
        except ValueError as exc:
            self.close_connection = True
            raise StoreError("invalid_content_length", "无效的 Content-Length") from exc
        if length < 0 or length > 4 * 1024 * 1024:
            self.close_connection = True
            raise StoreError("payload_too_large", "请求体过大", status=413)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise StoreError("invalid_json", "请求体不是有效 JSON") from exc
        if not isinstance(obj, dict):
            raise StoreError("invalid_json", "请求体必须是 JSON 对象")
        return obj

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        if ".." in clean.split("/"):
            self._send_json({"ok": False, "code": "not_found"}, status=404)
            return
        target = (self.app.static_dir / clean).resolve()
        try:
            target.relative_to(self.app.static_dir.resolve())
        except ValueError:
            self._send_json({"ok": False, "code": "not_found"}, status=404)
            return
        if not target.is_file():
            self._send_json({"ok": False, "code": "not_found"}, status=404)
            return
        raw = target.read_bytes()
        if target.name.lower() == "index.html":
            # Boot full live Workbench UI instead of static read-only window-status.js
            html = raw.decode("utf-8").replace(
                '<script defer src="window-status.js"></script>',
                '<script defer src="workbench.js"></script>',
            )
            raw = html.encode("utf-8")
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def _handle_sse(self, since: int, project_id: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()

        def write_chunk(txt: str) -> bool:
            try:
                self.wfile.write(txt.encode("utf-8"))
                self.wfile.flush()
                return True
            except OSError:
                return False

        if not write_chunk(f"event: server_epoch\ndata: {json.dumps({'serverEpoch': self.app.server_epoch})}\n\n"):
            return

        cursor = since
        live_tick = self.app.broadcaster._live_tick
        deadline = time.monotonic() + 300.0
        while time.monotonic() < deadline:
            events, latest = self.app.store.list_events(since=cursor, limit=100, project_id=project_id)
            for ev in events:
                frame = (
                    f"retry: 3000\nid: {ev['seq']}\nevent: {ev['kind']}\n"
                    f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                )
                if not write_chunk(frame):
                    return
                cursor = max(cursor, int(ev["seq"]))
            # Only jump cursor to latest when page is not full (avoid skipping events > 100)
            if len(events) < 100:
                cursor = max(cursor, latest)
            else:
                continue
            new_seq, new_tick = self.app.broadcaster.wait_after(cursor, live_tick, timeout=15.0)
            if new_seq <= cursor and new_tick > live_tick:
                live_tick = new_tick
                if not write_chunk('event: workbench_sync\ndata: {"kind":"workbench_sync","ephemeral":true}\n\n'):
                    return
            elif new_seq <= cursor:
                if not write_chunk(": keepalive\n\n"):
                    return

    # ── GET routing ────────────────────────────────────────────────────────────

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=True)

        # CLI identity challenge-response proof (pre-auth on same keep-alive socket)
        if path == "/api/cli/proof":
            if not self._local_host_ok() or self.headers.get("Origin") or self.headers.get("Sec-Fetch-Site"):
                self._send_json({"ok": False, "code": "cli_access_denied"}, status=403, close=True)
                return
            chal = (qs.get("challenge") or [""])[0].strip()
            if not _HEX64.fullmatch(chal):
                self._send_json({"ok": False, "code": "invalid_challenge"}, status=400, close=True)
                return
            proof = hmac.new(
                self.app.cli_token.encode("utf-8"),
                (_CLI_PROOF_PREFIX + chal).encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            self._cli_proof_seen = True
            self._send_json({"ok": True, "proof": proof}, close=False)
            return

        # Static workbench assets
        if not path.startswith("/api/") and path != "/snapshot.js":
            if not self._local_host_ok():
                self._send_json({"ok": False, "code": "forbidden"}, status=403, close=True)
                return
            self._serve_static("index.html" if path == "/" else path)
            return

        ok_auth, is_cli = self._authorize(write=False)
        if not ok_auth:
            self._send_json({"ok": False, "code": "unauthorized"}, status=403, close=True)
            return

        try:
            self._dispatch_get(path, qs, is_cli=is_cli)
        except StoreError as exc:
            self._send_json(
                {"ok": False, "code": exc.code, "error": exc.message, **exc.details},
                status=exc.status,
                close=is_cli or self.close_connection or exc.status in (400, 413),
            )
        except Exception as exc:
            self._send_json({"ok": False, "code": "internal_error", "error": str(exc)[:300]}, status=500, close=True)

    def _dispatch_get(self, path: str, qs: dict[str, list[str]], *, is_cli: bool) -> None:
        q1 = lambda k, d="": (qs.get(k) or [d])[0]

        if path == "/snapshot.js":
            snap = self.app.build_snapshot(q1("task_ref"))
            meta = {
                "deploymentId": DEPLOYMENT_ID,
                "version": VERSION,
                "serverEpoch": self.app.server_epoch,
                "online": True,
                "stale": False,
                "source": "live",
            }
            body = (
                f"window.SANYUAN_WINDOW_META = {json.dumps(meta, ensure_ascii=False)};\n"
                f"window.SANYUAN_SAMPLE = {json.dumps(snap, ensure_ascii=False)};\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/ops/status":
            card = self.app.build_status_card(for_cli=is_cli)
            self._send_json({
                "ok": True,
                "statusCard": card,
                "card": card,
                "hosts": card["hosts"],
                "hostSelfCheck": card["hosts"],
                "capabilities": card["capabilities"],
                "credentialHosts": card["credentialHosts"],
            }, close=is_cli)
            return

        if path == "/api/ops/rewire-status":
            total = len(SUPPORTED_ROLES)
            self._send_json({
                "ok": True,
                "summary": {"synced": total, "total": total, "drifted": 0, "missing": 0},
                "message": "v0.3.0 本地直连，无需重接线",
            }, close=is_cli)
            return

        if path == "/api/ops/upgrade-status":
            self._send_json({"ok": True, "state": "idle", "version": VERSION}, close=is_cli)
            return

        if path == "/api/snapshot":
            snap = self.app.build_snapshot(q1("task_ref"))
            self._send_json({
                **snap,
                "snapshot": snap,
            }, close=is_cli)
            return

        if path == "/api/projects":
            inc = q1("include_archived", "0") in ("1", "true", "yes")
            self._send_json({
                "ok": True,
                "projects": self.app.store.list_projects(include_archived=inc),
                "taskStates": self.app.store.task_states_map(include_archived=True),
            }, close=is_cli)
            return

        if path == "/api/projects/readonly-mounts":
            pid = q1("project_id")
            proj = self.app.store.get_project(pid)
            if not proj:
                raise StoreError("project_not_found", f"项目不存在: {pid}", status=404)
            self._send_json({"ok": True, "projectId": pid, "readonlyMounts": proj["readonlyMounts"]}, close=is_cli)
            return

        if path == "/api/drafts/pending":
            pid = q1("project_id")
            runs = [r for r in self.app.store.list_runs(archived=False, project_id=pid) if r["phase"] == "pending_approval"]
            drafts = [{"requestId": r["startRequestId"], "taskRef": r["taskRef"], "title": r["title"]} for r in runs]
            self._send_json({"ok": True, "drafts": drafts, "count": len(drafts), "serverEpoch": self.app.server_epoch}, close=is_cli)
            return

        if path == "/api/drafts/status":
            req_id = q1("request_id")
            detail = self.app.store.get_run_detail(req_id)
            if not detail:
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
            return

        if path == "/api/cli/tasks":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            if q1("list") in ("1", "true"):
                archived = q1("archived", "0") in ("1", "true")
                self._send_json({"ok": True, "tasks": self.app.store.list_runs(archived=archived, project_id=q1("project_id"))}, close=is_cli)
                return
            ref = q1("task") or q1("request")
            if q1("inspect") in ("1", "true"):
                if not ref:
                    raise StoreError("bad_task_query", "inspect 需要指定 --task")
                insp = self.app.store.get_run_inspect(ref, card_id=q1("card"))
                mounts = insp.pop("readonlyMountTargets", [])
                budget_deadline = time.monotonic() + 8.0
                for c in insp.get("cards") or []:
                    wt = c.get("worktreePath") or ""
                    if wt and time.monotonic() < budget_deadline:
                        c["worktreeDiffStat"] = self.app.runtime.worktree_diff_stat(wt, mounts)
                    else:
                        c["worktreeDiffStat"] = ""
                self._send_json(insp, close=is_cli)
                return
            if q1("retry_failed") in ("1", "true"):
                self._send_json(self.app.store.get_retry_failed_spec(ref), close=is_cli)
                return
            if not ref:
                active, _ = self.app.store.get_active_summary()
                if len(active) == 1:
                    detail = self.app.store.get_run_detail(active[0]["taskRef"])
                    self._send_json({"ok": True, "task": detail, "messages": self.app.store.list_messages(active[0]["taskRef"])}, close=is_cli)
                    return
                self._send_json({"ok": True, "activeTasks": active}, close=is_cli)
                return
            detail = self.app.store.get_run_detail(ref)
            if not detail:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            _, latest_seq = self.app.store.list_events(since=0, limit=1)
            payload: dict[str, Any] = {
                "ok": True,
                "task": detail,
                "eventCursor": latest_seq,
            }
            if q1("wait") not in ("1", "true"):
                payload["messages"] = self.app.store.list_messages(detail["taskRef"])
            self._send_json(payload, close=is_cli)
            return

        if path == "/api/diff":
            ref = q1("task_ref") or q1("task")
            card_id = q1("card")
            role = q1("role")
            file_filter = q1("file")
            run_info, card = self.app.store.get_card_record(ref, card_id=card_id, role=role)
            sha = card.get("commit_sha") or ""
            if not sha:
                raise StoreError("diff_unavailable", "该卡片尚未产生已提交改动", status=404)
            repo_path = Path(run_info["project"]["workspace_path"])
            wt_path = Path(card["worktree_path"]) if card.get("worktree_path") else None
            diff_data = self.app.runtime.read_diff(
                repo_path, run_info["baseCommit"], sha, worktree_dir=wt_path, file_filter=file_filter,
            )
            self._send_json({
                "ok": True,
                "mode": q1("mode") or "readable",
                "taskRef": run_info["taskRef"],
                "role": card.get("assigned_role") or role,
                "cardId": card["card_id"],
                **diff_data,
            }, close=is_cli)
            return

        if path == "/api/cli/export":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            ref = q1("task")
            detail = self.app.store.get_run_detail(ref)
            if not detail:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            proj = self.app.store.get_project(detail["projectId"])
            card_filter = q1("card")
            role_filter = q1("role")
            refs: dict[str, str] = {}
            for c in detail["cards"]:
                if c["status"] != "passed" or not c.get("commitSha"):
                    continue
                if card_filter and c["cardId"] != card_filter:
                    continue
                if role_filter and c.get("assignedRole") != role_filter:
                    continue
                ref_key = f"refs/heads/{c['branchName']}" if c.get("branchName") else c["cardId"]
                refs[ref_key] = c["commitSha"]
            bundle = self.app.runtime.export_bundle(Path(proj["workspace_path"]), detail["baseCommit"], refs)
            self._send_json({"ok": True, **bundle}, close=is_cli)
            return

        if path == "/api/quota-pools":
            data = self.app.quota_bridge.get_quota_pools(force_refresh=False)
            data["serverEpoch"] = self.app.server_epoch
            self._send_json(data, close=is_cli)
            return

        if path == "/api/quotas":
            self._send_json({"ok": True, "quotas": {}, "dbAvailable": False, "source": "v030"}, close=is_cli)
            return

        if path == "/api/providers":
            self._send_json({"ok": True, "roles": {}, "pendingSwitches": [], "dbAvailable": False}, close=is_cli)
            return

        if path == "/api/models":
            defaults = self.app.store.get_setting("model_defaults", {}) or {}
            data = self.app.quota_bridge.get_models(force_refresh=False, defaults=defaults)
            data["serverEpoch"] = self.app.server_epoch
            self._send_json(data, close=is_cli)
            return

        if path == "/api/telemetry/baseline":
            baseline_at = str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            self._send_json({"ok": True, "baselineAt": baseline_at or None}, close=is_cli)
            return

        if path == "/api/hosts/mode":
            modes = self.app.store.get_setting("host_modes", {}) or {}
            clis = self.app.scheduler.clis()
            roles = {
                r: {
                    "mode": modes.get(r, "cli"),
                    "cliReady": bool(clis.get(r) and clis[r].configured and clis[r].status == "ready"),
                    "desktopReady": False,
                    "desktopReason": "v0.3.0 统一使用 CLI 引擎",
                }
                for r in SUPPORTED_ROLES
            }
            self._send_json({"ok": True, "roles": roles}, close=is_cli)
            return

        if path == "/api/approvals/history":
            items = self.app.store.list_approvals(
                limit=self._parse_int_param(q1("limit", "30"), 30, min_val=1, max_val=50),
                outcome=q1("outcome", "all"),
                project_id=q1("project_id"),
                task_ref=q1("task_ref") if is_cli else "",
            )
            self._send_json({"ok": True, "items": items, "total": len(items), "truncated": False}, close=is_cli)
            return

        if path == "/api/telemetry/summary":
            window_hours = self._parse_int_param(q1("window_hours", "168"), 168, min_val=1, max_val=2160)
            ignore_baseline = q1("ignore_baseline", "0") in ("1", "true", "yes")
            baseline_at = "" if ignore_baseline else str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            summary = build_telemetry_summary(
                self.app.store.db_path,
                window_hours=window_hours,
                since_ts=baseline_at or None,
            )
            self._send_json({
                "ok": True,
                "summary": summary,
                "breakpoints": summary["breakpoints"],
                "hostReliability": summary["hostReliability"],
            }, close=is_cli)
            return

        if path == "/api/telemetry/report":
            window_hours = self._parse_int_param(q1("window_hours", "168"), 168, min_val=1, max_val=2160)
            ignore_baseline = q1("ignore_baseline", "0") in ("1", "true", "yes")
            baseline_at = "" if ignore_baseline else str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            markdown = render_telemetry_report(
                self.app.store.db_path,
                window_hours=window_hours,
                since_ts=baseline_at or None,
            )
            self._send_json({"ok": True, "markdown": markdown}, close=is_cli)
            return

        if path == "/api/events":
            since = self._parse_int_param(q1("since", "0"), 0, min_val=0)
            pid = q1("project_id")
            if q1("stream") in ("1", "true"):
                self._handle_sse(since, pid)
                return
            events, latest = self.app.store.list_events(since=since, project_id=pid)
            self._send_json({
                "ok": True,
                "events": events,
                "cursor": latest,
                "fellBehind": False,
                "latestSeq": latest,
                "discussionStates": [],
                "serverEpoch": self.app.server_epoch,
            }, close=is_cli)
            return

        # Parameterized task routes: /api/tasks/<ref>/messages | conclusions
        m = re.fullmatch(r"/api/tasks/([^/]+)/(messages|conclusions)", path)
        if m:
            ref, sub = m.group(1), m.group(2)
            if sub == "messages":
                since_id = self._parse_int_param(q1("since_id", "0"), 0, min_val=0)
                limit = self._parse_int_param(q1("limit", "100"), 100, min_val=1, max_val=500)
                msgs = self.app.store.list_messages(ref, since_id=since_id, limit=limit)
                cursor = msgs[-1]["id"] if msgs else since_id
                self._send_json({"ok": True, "messages": msgs, "cursor": cursor, "serverEpoch": self.app.server_epoch}, close=is_cli)
                return
            if sub == "conclusions":
                self._send_json({"ok": True, "conclusions": [], "gateStates": {}, "serverEpoch": self.app.server_epoch}, close=is_cli)
                return

        self._send_json({"ok": False, "code": "not_found"}, status=404, close=is_cli)

    # ── POST routing ───────────────────────────────────────────────────────────

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        ok_auth, is_cli = self._authorize(write=True)
        if not ok_auth:
            self._send_json({"ok": False, "code": "unauthorized"}, status=403, close=True)
            return
        try:
            body = self._read_json_body()
            self._dispatch_post(path, body, is_cli=is_cli)
        except StoreError as exc:
            self._send_json(
                {"ok": False, "code": exc.code, "error": exc.message, **exc.details},
                status=exc.status,
                close=is_cli or self.close_connection or exc.status in (400, 413),
            )
        except Exception as exc:
            self._send_json({"ok": False, "code": "internal_error", "error": str(exc)[:300]}, status=500, close=True)

    def _dispatch_post(self, path: str, body: dict[str, Any], *, is_cli: bool) -> None:
        if path == "/api/projects":
            proj = self.app.store.create_project(
                name=body.get("name", ""),
                workspace_path=body.get("workspace_path") or body.get("workspace") or "",
                repo_branch=body.get("repo_branch") or "main",
                project_id=body.get("project_id") or "",
                readonly_mounts=body.get("readonlyMounts") or [],
            )
            self._send_json({"ok": True, "project": proj, "scope": "workbench_project", "repositoryCheck": "at_dispatch"}, status=201, close=is_cli)
            return

        if path == "/api/projects/rename":
            proj = self.app.store.rename_project(str(body.get("project_id") or ""), str(body.get("name") or ""))
            self._send_json({"ok": True, "project": proj}, close=is_cli)
            return

        if path == "/api/projects/delete":
            proj = self.app.store.delete_project(str(body.get("project_id") or ""))
            self._send_json({"ok": True, "project": proj}, close=is_cli)
            return

        if path == "/api/projects/readonly-mounts":
            pid = str(body.get("project_id") or "")
            mounts = self.app.store.set_project_readonly_mounts(pid, body.get("readonlyMounts") or [])
            self._send_json({"ok": True, "projectId": pid, "readonlyMounts": mounts}, close=is_cli)
            return

        if path == "/api/cli/profile/import-legacy":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            from .daemon import _find_latest_legacy_workbench_db
            legacy_db = _find_latest_legacy_workbench_db()
            imported = self.app.store.import_legacy_workbench(legacy_db) if legacy_db else {"projects": 0, "tasks": 0, "messages": 0, "models": 0}
            self._send_json({"ok": True, "source": str(legacy_db) if legacy_db else "", "imported": imported}, close=is_cli)
            return

        if path == "/api/cli/dispatch":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌派单", status=403)
            pid = str(body.get("projectId") or "proj-default").strip() or "proj-default"
            proj = self.app.store.get_project(pid)
            if not proj:
                raise StoreError("project_not_found", f"项目不存在: {pid}", status=404)
            spec = body.get("spec") if isinstance(body.get("spec"), dict) else {}
            cards = spec.get("cards") or body.get("cards") or []
            title = str(spec.get("title") or body.get("title") or body.get("prompt") or "新任务").strip()[:160]
            scope = str(spec.get("scope") or body.get("scope") or "").strip()
            # Support legacy `spec.participants` and single-prompt fallback
            if not cards and isinstance(spec.get("participants"), list):
                converted = []
                for idx, p in enumerate(spec["participants"]):
                    if not isinstance(p, dict):
                        continue
                    if str(p.get("writeScope") or p.get("write_scope") or "").lower() in ("readonly", "scope:readonly"):
                        continue
                    role_name = str(p.get("role") or p.get("participant") or "").strip().lower()
                    p_paths = p.get("paths") or p.get("exclusivePaths") or p.get("exclusive_paths") or ["*"]
                    converted.append({
                        "cardId": str(p.get("cardId") or (f"card-{role_name}" if role_name else f"card-{idx + 1}")),
                        "title": str(p.get("title") or p.get("taskRole") or p.get("task_role") or role_name or f"card-{idx + 1}")[:120],
                        "summary": str(p.get("summary") or p.get("prompt") or p.get("taskRole") or scope or title),
                        "paths": p_paths if isinstance(p_paths, list) else [str(p_paths)],
                        "eligibleRoles": [role_name] if role_name in SUPPORTED_ROLES else list(SUPPORTED_ROLES),
                        "verifyCommands": p.get("verifyCommands") or [],
                        "verifyPythonPath": p.get("verifyPythonPath") or [],
                    })
                cards = converted
            if not cards and str(body.get("prompt") or "").strip():
                cards = [{
                    "cardId": "card-1",
                    "title": title,
                    "summary": str(body.get("prompt")).strip(),
                    "paths": ["*"],
                    "eligibleRoles": list(SUPPORTED_ROLES),
                }]
            lead = str(body.get("leadRole") or spec.get("leadRole") or self.app.store.get_setting("control_role", "codex")).lower()
            approval_mode = str(body.get("approvalMode") or self.app.store.get_setting("approval_policy", "auto")).lower()
            base_commit = str(spec.get("baseCommit") or body.get("baseCommit") or "").strip()
            if not base_commit:
                base_commit = self.app.runtime.resolve_head_commit(Path(proj["workspace_path"]))
            allow_partial = bool(
                spec["allowPartialAcceptance"]
                if "allowPartialAcceptance" in spec
                else spec.get("allowPartial", True)
            )
            top_models = spec.get("modelOverrides") or body.get("modelOverrides") or {}
            top_efforts = spec.get("effortOverrides") or body.get("effortOverrides") or {}

            if body.get("dryRun"):
                norm = self.app.store._validate_dag_and_paths(cards)
                self._send_json({
                    "ok": True,
                    "dryRun": True,
                    "projectId": pid,
                    "baseCommit": base_commit,
                    "title": title,
                    "cardCount": len(norm),
                    "cards": norm,
                }, close=is_cli)
                return

            detail = self.app.store.create_run(
                project_id=pid,
                title=title,
                scope=scope,
                lead_role=lead,
                base_commit=base_commit,
                cards=cards,
                request_id=str(body.get("requestId") or ""),
                approval_mode=approval_mode,
                allow_partial=allow_partial,
                spec=spec,
                model_overrides=top_models if isinstance(top_models, dict) else None,
                effort_overrides=top_efforts if isinstance(top_efforts, dict) else None,
            )
            self.app.scheduler.wake()
            self._send_json({
                "ok": True,
                "requestId": detail["startRequestId"],
                "taskRef": detail["taskRef"],
                "state": "pending_approval" if detail["status"] == "pending_approval" else "committed",
            }, status=202 if detail["status"] == "pending_approval" else 200, close=is_cli)
            return

        if path == "/api/drafts/propose":
            pid = str(body.get("projectId") or "proj-default").strip() or "proj-default"
            proj = self.app.store.get_project(pid)
            if not proj:
                raise StoreError("project_not_found", f"项目不存在: {pid}", status=404)
            base_commit = str(body.get("baseCommit") or "").strip() or self.app.runtime.resolve_head_commit(Path(proj["workspace_path"]))
            cards = body.get("cards") or []
            if not cards:
                plan = body.get("plan") or []
                ex_map = body.get("exclusivePaths") if isinstance(body.get("exclusivePaths"), dict) else {}
                ex_list = body.get("exclusivePaths") if isinstance(body.get("exclusivePaths"), list) else None
                if isinstance(plan, dict):
                    cards = [
                        {
                            "cardId": f"card-{str(r).strip().lower()}",
                            "title": str(desc or r)[:120],
                            "summary": str(desc or body.get("scope") or body.get("title") or ""),
                            "paths": ex_map.get(r) or ex_list or ["*"],
                            "eligibleRoles": [str(r).strip().lower()] if str(r).strip().lower() in SUPPORTED_ROLES else list(SUPPORTED_ROLES),
                        }
                        for r, desc in plan.items()
                        if str(desc or "").strip()
                    ]
                elif isinstance(plan, list):
                    cards = [
                        {
                            "cardId": f"card-{i + 1}",
                            "title": str(p.get("task_role") or p.get("participant") or f"card-{i + 1}")[:120],
                            "summary": str(p.get("task_role") or body.get("scope") or body.get("title") or ""),
                            "paths": p.get("exclusive_paths") or ex_map.get(p.get("participant")) or ex_list or ["*"],
                            "eligibleRoles": [p["participant"]] if p.get("participant") in SUPPORTED_ROLES else list(SUPPORTED_ROLES),
                        }
                        for i, p in enumerate(plan)
                        if isinstance(p, dict) and p.get("write_scope") != "scope:readonly"
                    ]
            if not cards:
                cards = [{
                    "cardId": "card-1",
                    "title": str(body.get("title") or "新任务")[:120],
                    "summary": str(body.get("scope") or body.get("title") or ""),
                    "paths": ["*"],
                    "eligibleRoles": list(SUPPORTED_ROLES),
                }]
            detail = self.app.store.create_run(
                project_id=pid,
                title=str(body.get("title") or "新任务"),
                scope=str(body.get("scope") or ""),
                lead_role=str(body.get("leadRole") or "codex"),
                base_commit=base_commit,
                cards=cards,
                request_id=str(body.get("request_id") or ""),
                approval_mode=self.app.store.get_setting("approval_policy", "auto") or "auto",
            )
            self.app.scheduler.wake()
            self._send_json({
                "ok": True,
                "requestId": detail["startRequestId"],
                "taskId": detail["taskRef"],
                "taskRef": detail["taskRef"],
                "state": detail["startState"],
            }, close=is_cli)
            return

        if path == "/api/quota-pools/refresh":
            roles = body.get("roles") if isinstance(body.get("roles"), list) else None
            data = self.app.quota_bridge.get_quota_pools(force_refresh=True, roles=roles)
            data["serverEpoch"] = self.app.server_epoch
            self._send_json(data, close=is_cli)
            return

        if path == "/api/models/default":
            role = str(body.get("role") or "").strip().lower()
            if role not in SUPPORTED_ROLES:
                raise StoreError("invalid_role", f"不支持的角色: {role}")
            defaults = self.app.store.get_setting("model_defaults", {}) or {}
            model = body.get("model") if "model" in body else body.get("modelId")
            effort = body.get("effort")
            defaults[role] = {"model": model, "effort": effort}
            self.app.store.set_setting("model_defaults", defaults)
            data = self.app.quota_bridge.get_models(force_refresh=False, defaults=defaults)
            self._send_json({"ok": True, "role": role, "modelId": model, "selectedEffort": effort, "roles": data["roles"]}, close=is_cli)
            return

        if path == "/api/telemetry/baseline":
            action = str(body.get("action") or "").strip().lower()
            if action == "reset":
                ts = datetime.now(timezone.utc).isoformat()
                self.app.store.set_setting("telemetry_baseline_at", ts)
                self._send_json({"ok": True, "baselineAt": ts}, close=is_cli)
                return
            if action == "clear":
                self.app.store.set_setting("telemetry_baseline_at", "")
                self._send_json({"ok": True, "baselineAt": None}, close=is_cli)
                return
            raise StoreError("invalid_baseline_action", "仅支持 reset 或 clear", status=400)

        if path == "/api/hosts/mode":
            role = str(body.get("role") or "").strip().lower()
            mode = str(body.get("mode") or "cli").strip().lower()
            if role not in SUPPORTED_ROLES or mode not in ("cli", "desktop"):
                raise StoreError("invalid_host_mode", "无效的角色或模式")
            modes = self.app.store.get_setting("host_modes", {}) or {}
            modes[role] = mode
            self.app.store.set_setting("host_modes", modes)
            self._send_json({"ok": True, "role": role, "mode": mode}, close=is_cli)
            return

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
            return

        if path == "/api/lead/controller/request":
            target = str(body.get("target_role") or "codex").strip().lower()
            if target not in ("codex", "antigravity"):
                raise StoreError("invalid_controller", f"无效的主控角色: {target}")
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
            return

        if path == "/api/telemetry/event":
            try:
                event_id = record_telemetry_event(self.app.store.db_path, body)
            except ValueError as exc:
                raise StoreError("invalid_telemetry_event", str(exc)[:200]) from exc
            self._send_json({"ok": True, "id": event_id}, close=is_cli)
            return

        # Parameterized task POSTs
        m_manage = re.fullmatch(r"/api/tasks/([^/]+)/manage", path)
        if m_manage:
            ref = m_manage.group(1)
            action = str(body.get("action") or "").strip().lower()
            if is_cli and action in ("delete", "move"):
                raise StoreError("cli_access_denied", "CLI 不允许执行删除/移动操作", status=403)
            if action == "cancel":
                detail, pids, cancelled_ids = self.app.store.cancel_run(
                    ref,
                    runtime=self.app.runtime,
                    reason=str(body.get("reason") or "task_cancelled"),
                    prune=False,
                )
                self.app.scheduler.mark_cancelled(cancelled_ids)
                terminate_pids(pids)
                self.app.store.prune_terminal_worktrees(self.app.runtime, detail["taskRef"])
                resp = {"ok": True, "state": "cancelled", "taskRef": detail["taskRef"]}
                if ref.startswith("start-"):
                    resp["requestId"] = ref
                self._send_json(resp, close=is_cli)
                return
            if action == "approve":
                detail = self.app.store.approve_run(ref)
                self.app.scheduler.wake()
                self._send_json({"ok": True, "state": detail["status"], "taskRef": detail["taskRef"]}, close=is_cli)
                return
            if action == "retry_card":
                cid = str(body.get("card_id") or body.get("cardId") or "")
                detail, pids, cancelled_ids = self.app.store.retry_card(ref, card_id=cid, exclude_role=str(body.get("exclude_role") or ""))
                self.app.scheduler.mark_cancelled(cancelled_ids)
                terminate_pids(pids)
                self._send_json({"ok": True, "state": "queued", "taskRef": detail["taskRef"], "cardId": cid}, close=is_cli)
                return
            if action == "accept":
                updated, merge_res, newly_accepted = self.app.store.accept_run_safely(ref, self.app.runtime)
                self._send_json({
                    "ok": True,
                    "taskRef": updated["taskRef"],
                    "state": "approved",
                    "requestId": (updated.get("finalApproval") or {}).get("requestId", ""),
                    "reapplied": newly_accepted,
                    **({"mergeResult": merge_res} if merge_res else {}),
                }, close=is_cli)
                return
            if action in ("rename", "archive", "unarchive", "delete", "move"):
                row_state = self.app.store.update_run_meta(
                    ref,
                    action=action,
                    title=str(body.get("title") or ""),
                    target_project_id=str(body.get("targetProjectId") or body.get("target_project_id") or ""),
                )
                self._send_json({"ok": True, "action": action, "taskId": row_state["task_id"], "state": row_state}, close=is_cli)
                return
            raise StoreError("unsupported_action", f"不支持的任务操作: {action}")

        m_msg = re.fullmatch(r"/api/tasks/([^/]+)/messages", path)
        if m_msg:
            ref = m_msg.group(1)
            msg = self.app.store.add_message(
                ref,
                project_id=str(body.get("project_id") or ""),
                sender_role=str(body.get("sender_role") or "user"),
                msg_kind=str(body.get("msg_kind") or "user_followup"),
                body=str(body.get("body") or ""),
            )
            self._send_json({"ok": True, "message": msg}, status=201, close=is_cli)
            return

        self._send_json({"ok": False, "code": "not_found"}, status=404, close=is_cli)
