"""Kimi R2 只读进度窗的 DSH 适配入口。

同一后端投影 → `kimi_contract.to_kimi_2_2` → Kimi R2 窗口。
共享工作台提供本机同源的草案建议、草案提交、状态查询和封存差异。审批留在 High IL 窗。
其余模式使用只读后端快照或本机合成服务。
"""
from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing, contextmanager
import hashlib
import importlib
import inspect
import hmac
import json
import math
import os
import re
import secrets
import select
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

WINDOW_DIR = Path(__file__).resolve().parent
sys.path[:0] = [str(WINDOW_DIR.parent / "src"), str(WINDOW_DIR), str(WINDOW_DIR.parent / "scripts")]

from trisession import (
    cc_switch_engine,
    cli_session,
    chat_events,
    kimi_renewal,
    lead_router,
    model_probe,
    ops_engine,
    user_profile,
    policy_bridge,
    project_store,
    quota_collector,
    quota_pool,
    quota_telemetry,
    readable_diff,
    review_runner,
    usage_telemetry,
)
from trisession.adapters import build_registry
from trisession.admin_auth import (
    call_admin_pipe,
    detach_console,
    get_current_windows_token_identity,
    load_coordinator_client,
    verify_protected_path,
)
from trisession.attempt_worktree import GitOutputLimitError
from trisession.core import Service
from trisession.dispatch_spec import (
    CARD_ID,
    DispatchSpecError,
    MAX_DISPATCH_TEXT,
    POOL_ROLES,
    normalize_dispatch_pool,
    normalize_exclusive_path,
)
from trisession.headless_coordinator import public_reason
from trisession.kimi_contract import to_kimi_2_2
from trisession.shared_task_start import APPROVAL_POLICIES, DRAFT_ID, EXECUTION_MODE_ROLES
from trisession.shared_diff import MAX_DIFF_BYTES, validate_diff_rows, validate_unified_diff
from trisession.snapshot import EXTENDED_SHARED_ROLE_NAMES, SHARED_ROLE_NAMES, _public_ref, build_snapshot

from approval_window import MAX_TASK_DRAFT_BYTES, submit_task_draft
from board_window import WindowState

VENDOR = WINDOW_DIR / "kimi_vendor"
SHARED_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
              "font-src 'self'; connect-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
WORKBENCH_CSP = SHARED_CSP.replace("connect-src 'none'", "connect-src 'self'")
DRAFT_STATUS_PATH = "/api/drafts/status"
DRAFT_PROPOSE_PATH = "/api/drafts/propose"
DRAFT_CHAT_PATH = "/api/drafts/chat"
DRAFT_PENDING_PATH = "/api/drafts/pending"
CLI_TASKS_PATH = "/api/cli/tasks"
CLI_DISPATCH_PATH = "/api/cli/dispatch"
CLI_EXPORT_PATH = "/api/cli/export"
CLI_PROOF_PATH = "/api/cli/proof"
CLI_PROFILE_IMPORT_PATH = "/api/cli/profile/import-legacy"
DIFF_PATH = "/api/diff"
PROJECTS_PATH = "/api/projects"
PROJECT_RENAME_PATH = "/api/projects/rename"
PROJECT_DELETE_PATH = "/api/projects/delete"
TASK_MESSAGES_RE = re.compile(r"^/api/tasks/([^/]+)/messages$")
TASK_MANAGE_RE = re.compile(r"^/api/tasks/([^/]+)/manage$")
TASK_GATE_DECIDE_RE = re.compile(r"^/api/tasks/([^/]+)/gates/([^/]+)/decide$")
TASK_CONCLUSIONS_RE = re.compile(r"^/api/tasks/([^/]+)/conclusions$")
QUOTAS_PATH = "/api/quotas"
PROJECT_MOUNTS_PATH = "/api/projects/readonly-mounts"
QUOTA_POOLS_PATH = "/api/quota-pools"
QUOTA_POOLS_REFRESH_PATH = "/api/quota-pools/refresh"
MODELS_PATH = "/api/models"
MODELS_DEFAULT_PATH = "/api/models/default"
PROVIDERS_PATH = "/api/providers"
PROVIDERS_SWITCH_PATH = "/api/providers/switch"
LEAD_PLAN_PATH = "/api/lead/plan"
LEAD_DISCUSS_PATH = "/api/lead/discuss"
LEAD_BAKEOFF_SUMMARY_PATH = "/api/lead/bakeoff-summary"
LEAD_BLUEPRINT_PATH = "/api/lead/blueprint"
LEAD_BLUEPRINT_REVISE_PATH = "/api/lead/blueprint/revise"
EVENTS_PATH = "/api/events"
POLICY_REQUEST_PATH = "/api/policy/request"
APPROVALS_HISTORY_PATH = "/api/approvals/history"
LEAD_CONTROLLER_REQUEST_PATH = "/api/lead/controller/request"
SESSIONS_REBIND_REQUEST_PATH = "/api/sessions/rebind/request"
APPROVAL_FOCUS_PATH = "/api/approval/focus"
REVIEWS_PATH = "/api/reviews"
REVIEWS_RUN_PATH = "/api/reviews/run"
OPS_STATUS_PATH = "/api/ops/status"
OPS_CLI_REPIN_PATH = "/api/ops/cli-repin"
OPS_REWIRE_STATUS_PATH = "/api/ops/rewire-status"
OPS_UPGRADE_STATUS_PATH = "/api/ops/upgrade-status"
OPS_TRAY_FOCUS_PATH = "/api/ops/tray-focus"
KIMI_SUBSCRIPTION_OPEN_PATH = "/api/ops/kimi-subscription"
_KIMI_SUBSCRIPTION_URL = "https://www.kimi.com/settings/subscription"
OPS_CREDENTIAL_DIALOG_PATH = "/api/ops/credential-dialog"
HOST_MODES_PATH = "/api/hosts/mode"
OFFICIAL_LOGIN_ARGS = {
    "codex": ("login",),
    "kimicode": ("login", "--region", "mainland-cn"),
    "antigravity": ("acp", "--login"),
    "opencode": ("auth", "login", "opencode-go"),
    "dsh": (),
    "kimiwork": (),
}
MANUAL_LOGIN_ROLES = frozenset(("dsh", "kimiwork"))
REAUTH_ROLES = frozenset((*OFFICIAL_LOGIN_ARGS, "zcode"))
TELEMETRY_EVENT_PATH = "/api/telemetry/event"
TELEMETRY_SUMMARY_PATH = "/api/telemetry/summary"
TELEMETRY_REPORT_PATH = "/api/telemetry/report"
MAX_TELEMETRY_EVENT_BYTES = 4096
_LOCAL_PROBE_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError, OverflowError)
MAX_WORKBENCH_POST_BYTES = MAX_TASK_DRAFT_BYTES
MAX_DRAFT_CHAT_BYTES = 32768
MAX_DRAFT_CHAT_CHARS = 2400
MAX_DRAFT_CHAT_MESSAGES = 12
_DRAFT_LABELS = {"标题": "title", "目标": "title", "范围": "scope", "目标与范围": "scope",
                 **{role: role for role in SHARED_ROLE_NAMES},
                 **{name.lower(): role for role, name in SHARED_ROLE_NAMES.items()}}
_DRAFT_ASSIGNMENT = re.compile(
    r"(?:请)?(?:让|由|安排)\s*(" + "|".join(re.escape(label) for label in _DRAFT_LABELS
                                          if _DRAFT_LABELS[label] in SHARED_ROLE_NAMES)
    + r")(?![a-z0-9_-])\s*(?:负责|来)?\s*(\S.*)", re.I,
)
_DRAFT_REMOVE = re.compile(r"(?:移除|取消|去掉)\s*([^。！？!?]+)[。！？!?]?", re.I)
DRAFT_STATES = {"pending", "queued", "stale", "expired", "rejected", "committed", "cancelled"}
_TASK_FAILURE_CODES = ("all_workers_blocked", "all_cards_failed", "pool_partial_disallowed")
_TERMINAL_PHASES = {"已验收": "accepted", "已验收 · 当前待核": "accepted", "已取消": "cancelled",
                    "工单已结束 · 未验收": "failed"}
_TERMINAL_TASK_STATES = {"accepted", "completed", "done", "closed", "cancelled",
                         "pool_closed", "failed", "rejected", "expired"}
DRAFT_ERRORS = {
    "active_write_paths_conflict": 409,
    "max_active_tasks_reached": 409,
    "desktop_role_busy": 409,
    "unconfirmed_write_lock": 409,
    "historical_task_readonly": 409,
    "task_paused": 409,
    "cli_write_paths_overlap": 400,
    "invalid_cli_write_paths": 400,
    "invalid_exclusive_path": 400,
    "external_write_paths_required": 400,
    "project_repo_invalid": 400,
    "project_repo_unreadable": 403,
    "project_repo_preview_limit": 413,
    "project_repo_import_limit": 413,
    "project_repo_scratch_untrusted": 503,
    "project_base_unavailable": 409,
    "project_staging_acl_unverified": 503,
    "project_staging_unavailable": 503,
    "project_base_pin_unreadable": 503,
    "project_base_pin_failed": 503,
    "approval_ledger_busy": 503,
    "approval_ledger_unavailable": 503,
    "approval_material_invalid": 409,
    "project_workspace_mismatch": 409,
    "approval_mode_mismatch": 409,
    "bad_task_draft": 400,
    "worktree_base_mismatch": 409,
    "blueprint_revision_conflict": 409,
    "controller_binding_required": 409,
    "pool_cli_policy_required": 409,
    "pool_cli_role_unavailable": 409,
    "stale": 409,
    "bad_model_override": 400,
    "bad_effort_override": 400,
    "bad_execution_mode": 400,
    "invalid_cli_card_text": 400,
    "invalid_cli_execution_options": 400,
    "invalid_cli_card_verify_commands": 400,
    "bad_card_timeout": 400,
    "cli_execution_unavailable": 409,
    "desktop_execution_unavailable": 409,
    "task_draft_changed": 409,
    "approval_queue_full": 409,
    "task_draft_not_found": 404,
    "task_start_disabled": 503,
}
SHARED_REFRESH_SECONDS = 8
SHARED_PIPE_TIMEOUT_SECONDS = 5
SHARED_ASSETS = {"styles.css", "app.js", "dsh-adapter.js", "public-projection.js", "workbench.js"}
SHARED_STATUS_JS = """
(() => {
  const host = document.querySelector(".header-actions");
  if (!host) return;
  const meta = window.SANYUAN_WINDOW_META;
  let badge = document.getElementById("window-health");
  if (!badge) {
    badge = document.createElement("span");
    badge.id = "window-health";
    badge.setAttribute("role", "status");
    host.prepend(badge);
  }
  badge.className = "status-badge " + (meta.online ? "status-delivered" : "status-needs-verification");
  badge.textContent = meta.online ? "在线 · " + meta.lastSuccessAt :
      (meta.lastSuccessAt ? "离线 · 最后快照 " + meta.lastSuccessAt : "离线 · 暂无快照");
})();
"""


_DEMO_CACHE: dict[str, Any] | None = None


def _credential_profile_and_status(shared_config_dir: Path | str | None) -> tuple[Path | None, Path]:
    if not shared_config_dir:
        return None, Path("__nonexistent__")
    pub = Path(shared_config_dir)
    profile_dir = pub.parent / "zcode-profile"
    return profile_dir, profile_dir / "host-credentials-status.json"


def _read_sanitized_credential_hosts(shared_config_dir: Path | str | None) -> list[dict[str, Any]]:
    try:
        from scripts import host_credential_dialog as hcd
    except Exception:
        try:
            import host_credential_dialog as hcd
        except Exception:
            return [{
                "role": "zcode",
                "label": "Z-Code",
                "configured": False,
                "verified": False,
                "sourceMode": "unconfigured",
                "desktopAvailable": False,
            }]
    profile, status_path = _credential_profile_and_status(shared_config_dir)
    rec = hcd.read_sanitized_host_status(status_path)
    rec["verified"] = bool(profile and rec.get("verified") and model_probe.read_verified_zcode_selection(profile))
    desktop_found = hcd.inspect_desktop_zcode_providers(Path.home())
    rec["desktopAvailable"] = bool(desktop_found)
    if desktop_found and not rec.get("providerName"):
        rec["providerName"] = str(desktop_found[0].get("providerName") or "")
    return [rec]


def _launch_host_credential_dialog(role: str, shared_config_dir: Path | None) -> dict[str, Any]:
    if role != "zcode":
        return {"ok": False, "code": "unsupported_credential_role"}
    if os.name == "nt":
        from trisession.cc_switch_engine import _medium_desktop_identity

        if not _medium_desktop_identity(get_current_windows_token_identity()):
            return {"ok": False, "code": "medium_desktop_required"}
    script = WINDOW_DIR.parent / "scripts" / "host_credential_dialog.py"
    if not script.is_file():
        return {"ok": False, "code": "credential_dialog_script_missing"}
    args = [sys.executable, "-I", "-S", "-B", str(script), "--gui", "--role", role]
    if shared_config_dir is not None:
        profile_dir, status_path = _credential_profile_and_status(shared_config_dir)
        assert profile_dir is not None
        if not profile_dir.is_dir():
            return {"ok": False, "code": "zcode_profile_not_provisioned"}
        args.extend(["--profile-dir", str(profile_dir), "--status-file", str(status_path)])
    creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        child = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation,
        )
    except OSError:
        return {"ok": False, "code": "credential_dialog_launch_failed"}
    return {"ok": True, "process": child}


# Parse only known device-flow labels. Never keep the CLI's raw output: it may
# contain credentials, usernames or full URLs. Continue draining both pipes even
# after a long line, so a noisy child cannot block on a full pipe.
def _dispatch_details(result):
    from trisession.readable_diff import redact_secrets_only

    roles = set(EXTENDED_SHARED_ROLE_NAMES)
    choices = roles | set(APPROVAL_POLICIES)
    allowed_fields = {
        "modelOverrides", "effortOverrides", "executionModes",
        "cards", "cardId", "title", "summary", "paths",
        "eligibleRoles", "maxAttempts", "verifyCommands", "timeoutSeconds", "handoffMode", "verifyPythonPath",
    }
    details = {}
    for key, allowed in (("role", roles), ("field", allowed_fields),
                         ("requested", choices), ("current", choices)):
        value = result.get(key)
        if key in result and (value is None or isinstance(value, str) and value in allowed):
            details[key] = value
    missing = result.get("missingRoles")
    if isinstance(missing, list) and len(missing) <= len(roles) and all(
            isinstance(role, str) and role in roles for role in missing):
        details["missingRoles"] = missing
    cards = result.get("cards")
    if isinstance(cards, list) and 1 <= len(cards) <= 16 and all(
            isinstance(card, str) and re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,47}", card) for card in cards):
        details["cards"] = cards
    card_id = result.get("cardId")
    if isinstance(card_id, str) and CARD_ID.fullmatch(card_id):
        details["cardId"] = card_id
    for int_key, hi in (("cardIndex", 16), ("length", 1_000_000), ("maxLength", 1_000_000)):
        ival = result.get(int_key)
        if type(ival) is int and 0 <= ival <= hi:
            details[int_key] = ival
    raw_value = result.get("value")
    if (isinstance(raw_value, str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", raw_value)
            and redact_secrets_only(raw_value) == raw_value):
        details["value"] = raw_value
    raw_reason = result.get("reason")
    if isinstance(raw_reason, str) and re.fullmatch(r"[a-z0-9_]{1,64}", raw_reason):
        details["reason"] = raw_reason
    for list_key, pat, limit in (
        ("allowed", r"[A-Za-z0-9._:/-]{1,128}", 32),
        ("allowedExecutables", r"[A-Za-z0-9._-]{1,64}", 32),
    ):
        items = result.get(list_key)
        if (isinstance(items, list) and len(items) <= limit
                and all(isinstance(item, str) and re.fullmatch(pat, item) for item in items)):
            details[list_key] = items
    raw_unexpected = result.get("unexpectedFields")
    if isinstance(raw_unexpected, list):
        safe_unexpected = [
            item for item in raw_unexpected
            if isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", item)
            and redact_secrets_only(item) == item
        ][:16]
        if safe_unexpected:
            details["unexpectedFields"] = safe_unexpected
    scope = result.get("details")
    if isinstance(scope, dict):
        sanitized = {}
        ref_pattern = r"(?:TASK-[0-9A-F]{8}|start-[0-9a-f]{32})"

        def safe_path(path):
            if isinstance(path, str) and (path == "*" or re.fullmatch(r"[A-Za-z0-9_./-]{1,128}", path)):
                return redact_secrets_only(path)
            return None

        def safe_ref(ref):
            return isinstance(ref, str) and re.fullmatch(ref_pattern, ref)

        rows = []
        if isinstance(scope.get("conflicts"), list):
            for item in scope["conflicts"][:16]:
                if not isinstance(item, dict):
                    continue
                path, conflict_path = safe_path(item.get("path")), safe_path(item.get("conflictPath"))
                kind = item.get("conflictKind")
                if not path or not conflict_path or kind not in ("same_draft", "active_task", "pending_draft", "queued_draft"):
                    continue
                entry = {"path": path, "conflictPath": conflict_path, "conflictKind": kind}
                ref = item.get("conflictRef")
                if safe_ref(ref):
                    entry["conflictRef"] = ref
                for key in ("cardId", "conflictCardId"):
                    value = item.get(key)
                    if isinstance(value, str) and CARD_ID.fullmatch(value):
                        entry[key] = value
                rows.append(entry)
            sanitized["conflicts"] = rows
        if isinstance(scope.get("conflictingPaths"), list):
            sanitized["conflictingPaths"] = [p for item in scope["conflictingPaths"][:16] if (p := safe_path(item))]
        if isinstance(scope.get("conflictingTaskRefs"), list):
            sanitized["conflictingTaskRefs"] = [ref for ref in scope["conflictingTaskRefs"][:16] if safe_ref(ref)]
        for key in ("activeTaskCount", "maxActiveTasks"):
            value = scope.get(key)
            if type(value) is int and 0 <= value <= 4096:
                sanitized[key] = value
        busy = scope.get("busyRole")
        if isinstance(busy, str) and busy in roles:
            sanitized["busyRole"] = busy
        if safe_ref(scope.get("conflictRef")):
            sanitized["conflictRef"] = scope["conflictRef"]
        if sanitized:
            details["details"] = sanitized
    return details


class _DispatchRejection(ValueError):
    def __init__(self, code, **details):
        super().__init__(code)
        self.details = details


class _LoginCapture:
    _LINE_LIMIT = 16384
    _CODE = re.compile(r"^\s*(?:If the browser did not open, paste the URL above and )?enter code:\s*([A-Z0-9-]{4,24})\s*$")
    _URL = re.compile(r"^\s*Opening browser for Kimi device login:\s*(\S+)\s*$")

    def __init__(self, child=None):
        self._lock = threading.Lock()
        self._code = self._url = None
        self._url_code = None
        self._config_error = False
        self._challenge = False
        self._partial = {}
        self._threads = []
        for label, stream in () if child is None else (("stdout", child.stdout), ("stderr", child.stderr)):
            if stream is not None:
                thread = threading.Thread(target=self._drain, args=(label, stream), daemon=True)
                self._threads.append(thread)
                thread.start()

    @staticmethod
    def _safe_url(value):
        try:
            parts = urlsplit(value)
            if (parts.scheme != "https" or parts.netloc not in
                    ("kimi.com", "kimi.ai", "www.kimi.com", "www.kimi.ai")
                    or parts.path not in ("/code", "/device", "/oauth/device", "/code/device", "/code/authorize_device")
                    or parts.query or parts.fragment or parts.username is not None
                    or parts.password is not None or parts.port is not None):
                return None
            return value
        except ValueError:
            return None

    @classmethod
    def _parse_url(cls, value):
        try:
            parts = urlsplit(value)
            if parts.fragment:
                return None, None
            clean = parts._replace(query="").geturl()
            if not cls._safe_url(clean):
                return None, None
            if not parts.query:
                return clean, None
            fields = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True,
                               max_num_fields=2)
            if (len(fields) != 1 or fields[0][0] != "user_code"
                    or not re.fullmatch(r"[A-Z0-9-]{4,24}", fields[0][1])):
                return None, None
            # Do not include even the approved short code in the returned URL.
            return clean, fields[0][1]
        except ValueError:
            return None, None

    def _parse(self, raw):
        text = raw.decode("utf-8", "replace").rstrip("\r")
        code = self._CODE.fullmatch(text)
        url = self._URL.fullmatch(text)
        lower = text.lower()
        with self._lock:
            if code or url:
                self._challenge = True
            if code and code.group(1) == code.group(1).upper():
                self._code = code.group(1)
            if url:
                self._url, self._url_code = self._parse_url(url.group(1))
            if "invalid configuration" in lower or ("config.toml" in lower and
                    any(word in lower for word in ("invalid", "error", "failed"))):
                self._config_error = True

    def feed(self, label, chunk):
        line = self._partial.get(label, b"")
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            if line is not None:
                line = line + part if len(line) + len(part) <= self._LINE_LIMIT else None
            if index < len(parts) - 1:
                if line:
                    self._parse(line)
                line = b""
        self._partial[label] = line

    def saw_challenge(self):
        with self._lock:
            return self._challenge

    def _drain(self, label, stream):
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                self.feed(label, chunk)
            self.feed(label, b"\n")
        except (OSError, ValueError, TypeError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def snapshot(self, *, finished=False):
        if finished:
            for thread in self._threads:
                thread.join(timeout=0.2)
        with self._lock:
            url = self._url if self._url_code is None or self._url_code == self._code else None
            return self._code, url, self._config_error


def _login_failure(role, config_error=False):
    if role == "kimicode" and config_error:
        return {"errorCode": "kimi_config_invalid", "errorMessage":
                "Kimi Code 本机配置校验失败，请运行 kimi doctor config 检查配置后重试。"}
    return {"errorCode": "login_process_failed", "errorMessage": "授权程序未成功完成，请检查宿主登录状态后重试。"}


@contextmanager
def _official_login_command(role: str, public_dir: Path | None, region: str | None):
    from contextlib import nullcontext
    from trisession.admin_auth import active_console_session_id
    from trisession.cc_switch_engine import _medium_desktop_identity
    from trisession.cli_contract import verified_cli_version
    from trisession.cli_trust import verified_cli

    token = get_current_windows_token_identity()
    if os.name != "nt" or public_dir is None or not _medium_desktop_identity(token):
        raise PermissionError("medium_desktop_required")
    runner = public_dir / "headless-runner.json"
    if not verify_protected_path(runner):
        raise PermissionError("login_pin_unavailable")
    config = json.loads(runner.read_bytes())
    if token.user_sid != config["desktopSid"] or token.session_id != active_console_session_id():
        raise PermissionError("medium_desktop_required")
    args = OFFICIAL_LOGIN_ARGS[role]
    if role == "kimiwork":
        launch = nullcontext({"path": Path(os.environ["SystemRoot"]) / "explorer.exe"})
        args = (r"shell:AppsFolder\com.moonshot.kimichat",)
    else:
        pin = config["cli"][role]
        if role == "dsh":
            from trisession.cli_repin import desktop_pin
            pin, _ = desktop_pin(public_dir, role, credential=config.get("credential"))
        launch = verified_cli(role, pin, allow_opt_in=True,
                              **({"public_dir": public_dir} if role == "codex" else {}))
        if role == "kimicode" and region in kimi_renewal.REGIONS:
            args = ("login", "--region", region)
    # The native login window gets the desktop profile and OS settings. Provider
    # overrides, injected Node options and secrets from the board's env stay local.
    names = {
        "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "COMSPEC",
        "USERPROFILE", "USERNAME", "USERDOMAIN", "HOMEDRIVE", "HOMEPATH",
        "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
        "TEMP", "TMP", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in names}
    with launch as identity:
        if role != "kimiwork":
            verified_cli_version(role, identity)
        yield [str(identity["path"]), *args], env


def _start_official_login(role: str, public_dir: Path | None, region: str | None = None) -> subprocess.Popen:
    options = {"creationflags": 0 if role in MANUAL_LOGIN_ROLES else subprocess.CREATE_NEW_CONSOLE}
    if role == "kimicode":
        options.update(creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    with _official_login_command(role, public_dir, region) as (argv, env):
        return subprocess.Popen(argv, cwd=Path.home(), env=env, shell=False, **options)


_KIMI_LOGIN_ERRORS = {
    "kimi_renewal_required": "当前凭据无法静默续期，请确认后换号或强制重登。",
    "kimi_renewal_timeout": "授权程序已超时。请重新发起。",
    "kimi_credential_unverified": "Kimi CLI 尚未写入可验证的新凭据。",
    "kimi_credential_commit_unavailable": "系统未能安全更新 Kimi 凭据，请在官方 Kimi Code 完成操作。",
    "kimi_region_mismatch": "地区与 Kimi Code 当前官方配置不一致，请先在官方客户端切换地区。",
    "kimi_credential_changed": "Kimi 凭据已更新，刷新额度后再核对。",
    "kimi_switch_conflict": "授权期间 Kimi Code 凭据或配置发生变化，请重新确认后重试。",
}


def _run_managed_kimi_login(public_dir, region, mode, capture, cancelled, *, force_on_401=False, expected_digest=None):
    from trisession.headless_job import run_headless_process

    with _official_login_command("kimicode", public_dir, region) as (argv, env):
        doctor = run_headless_process([argv[0], "doctor", "config"], Path.home(), env=env,
                                      timeout=15, output_limit=64 * 1024, cancelled=cancelled)
        if doctor.status != "exited" or doctor.exit_code != 0:
            raise kimi_renewal.KimiAuthError("kimi_config_invalid")

        opened = False

        def observe(label, chunk):
            nonlocal opened
            capture.feed(label, chunk)
            if mode == "switch" and not opened:
                code, url = _kimi_device_challenge(capture, region)
                if code and url:
                    opened = True
                    try:
                        os.startfile(url + "?" + urlencode({"user_code": code}))
                    except OSError:
                        pass  # The same verified URL remains available in the workbench.

        def launch(stage, _selected_region, timeout):
            # Keep the disposable credential directory out of the child's current directory
            # so immediate cleanup after Job cancellation does not contend with that handle.
            # Only the validated challenge observer may open the official browser link.
            return run_headless_process(
                argv, Path.home(), env={**{k: v for k, v in env.items() if k.upper() != "PATH"},
                                  "PATH": "", "KIMI_CODE_HOME": str(stage)}, timeout=timeout,
                output_limit=64 * 1024, on_output=observe,
                cancelled=lambda: cancelled() or (mode == "renew" and capture.saw_challenge()),
            )

        return kimi_renewal.run_login(Path.home(), region=region, mode=mode, launch=launch,
                                      cancelled=cancelled, saw_challenge=capture.saw_challenge, force_on_401=force_on_401,
                                      expected_digest=expected_digest)


def _kimi_device_challenge(capture, region):
    code, url, _ = capture.snapshot()
    domains = ("kimi.ai", "www.kimi.ai") if region == "global" else ("kimi.com", "www.kimi.com")
    if code and url and urlsplit(url).netloc in domains:
        return code, url
    return None, None


def _draft_messages(raw: bytes) -> list[str]:
    fields = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=tuple)
    if not isinstance(fields, tuple) or len(fields) != 1:
        raise ValueError("invalid draft message")
    field, value = fields[0]
    if field == "message":
        value = [(("role", "user"), ("content", value))]
    if field not in ("message", "messages") or not isinstance(value, list) or not (
            1 <= len(value) <= MAX_DRAFT_CHAT_MESSAGES and len(value) % 2):
        raise ValueError("invalid draft conversation")
    user_turns = []
    for index, turn in enumerate(value):
        if not isinstance(turn, tuple) or len(turn) != 2 or set(dict(turn)) != {"role", "content"}:
            raise ValueError("invalid draft turn")
        entry = dict(turn)
        role = "assistant" if index % 2 else "user"
        if entry["role"] != role or not isinstance(entry["content"], str):
            raise ValueError("invalid draft role")
        content = entry["content"].replace("\r\n", "\n")
        if (not content.strip() or len(content) > MAX_DRAFT_CHAT_CHARS
                or any(unicodedata.category(ch).startswith("C") and ch != "\n" for ch in content)):
            raise ValueError("invalid draft message")
        if role == "user":
            user_turns.append(content)
    return user_turns


def _draft_turn(message: str):
    entries: dict[str, list[str]] = {"scope": []}
    removed = set()
    replace_scope = False
    current = "scope"
    for line in message.splitlines():
        remove = _DRAFT_REMOVE.fullmatch(line.strip())
        role = _DRAFT_LABELS.get(remove[1].strip().lower()) if remove else None
        if role in SHARED_ROLE_NAMES.keys() - {"codex"}:
            removed.add(role)
            entries.pop(role, None)
            current = "scope"
            continue
        labelled = re.fullmatch(r"\s*([^:：]{1,16})[:：]\s*(.*)", line)
        field = _DRAFT_LABELS.get(labelled[1].strip().lower()) if labelled else None
        if field:
            removed.discard(field)
            replace_scope = replace_scope or field == "scope"
            current, line = field, labelled[2]
        elif assignment := _DRAFT_ASSIGNMENT.fullmatch(line.strip()):
            role = _DRAFT_LABELS[assignment[1].lower()]
            removed.discard(role)
            entries.setdefault(role, []).append(assignment[2])
            current = "scope"
        if line.strip():
            entries.setdefault(current, []).append(line.strip())
        if current == "title":
            current = "scope"
    return entries, removed, replace_scope


def _compose_draft(turns: list[str]) -> dict[str, Any]:
    title = ""
    scope_parts = []
    plan = {}
    for message in turns:
        entries, removed, replace_scope = _draft_turn(message)
        if entries.get("title"):
            title = entries["title"][-1]
        if replace_scope and entries["scope"]:
            scope_parts.clear()
        scope_parts.extend(entries["scope"])
        for role in removed:
            plan.pop(role, None)
        plan.update({role: "\n".join(entries[role])[:3000] for role in SHARED_ROLE_NAMES if role in entries})
    scope = "\n".join(scope_parts) or turns[0].strip()
    title = title or scope.splitlines()[0]
    title = re.split(r"[。！？!?]", title, maxsplit=1)[0].strip() or title
    plan.setdefault("codex", "汇总已交回的成果和验收证据。")
    reply = "已整理到草案。请核对范围和分工。" if len(plan) > 1 else "已整理目标和范围。请选一个执行端并填写分工。"
    if len(scope) > MAX_DRAFT_CHAT_CHARS:
        scope = scope[-MAX_DRAFT_CHAT_CHARS:].strip()
        reply = "范围已保留最近内容。请核对前文和分工。"
    return {"ok": True, "title": title[:160], "scope": scope, "plan": plan, "reply": reply}


def _draft_suggestion(raw: bytes) -> dict[str, Any]:
    turns = _draft_messages(raw)
    try:
        return _compose_draft(turns)
    except (ValueError, RuntimeError):
        last = turns[-1].strip()
        return {"ok": True, "title": last.splitlines()[0][:160], "scope": last,
                "plan": {"codex": "汇总已交回的成果和验收证据。"},
                "reply": "已保留最后一条需求。请核对前文并填写分工。"}


def _demo_snapshot() -> dict[str, Any]:
    global _DEMO_CACHE
    if _DEMO_CACHE is not None:
        return _DEMO_CACHE
    import tempfile
    from datetime import datetime, timezone

    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw) / "state"
        service = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
        service.bind(role="codex", host="codex-desktop", session_id="c1", account="a",
                     workspace="w", host_version="v", transport="self", harness="codex",
                     actor="codex")
        for role, host, sid in (("dsh", "dsh-desktop", "d1"), ("kimi", "kimi-desktop", "k1")):
            evidence = {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
                        "host_version": "v", "host": host, "session_id": sid, "verified": True}
            service.bind(role=role, host=host, session_id=sid, account="a", workspace="w",
                         host_version="v", transport="synthetic", harness=role,
                         evidence=evidence, verified=True, actor="codex")
        task = service.create_task(title="Kimi 只读窗联合调")["task"]["task_id"]
        service.dispatch(task_id=task)
        _DEMO_CACHE = to_kimi_2_2(build_snapshot(service, task))
        return _DEMO_CACHE


def _safe_task_ref_segment(raw_segment: str) -> str:
    if "%" in raw_segment:
        decoded = unquote(raw_segment)
        if "/" in decoded or "\\" in decoded or ".." in decoded:
            raise ValueError("invalid_task_id")
        raw_segment = decoded
    return project_store._validate_task_id(raw_segment)


def _redact_unified_diff_doc(raw_unified: str, suffix: str) -> tuple[str, bool]:
    if not raw_unified:
        return "", False
    raw_redacted, raw_ambig = readable_diff._redact_document_checked(raw_unified, suffix=suffix)
    if raw_ambig:
        return "", True

    lines = raw_unified.split("\n")
    old_lines: list[str] = []
    new_lines: list[str] = []
    kinds: list[tuple[str, int, int]] = []
    for line in lines:
        if line.startswith(("diff ", "index ", "--- ", "+++ ", "@@ ", "\\")):
            kinds.append(("hdr", -1, -1))
        elif line.startswith("-"):
            old_idx = len(old_lines)
            old_lines.append(line[1:])
            kinds.append(("-", old_idx, -1))
        elif line.startswith("+"):
            new_idx = len(new_lines)
            new_lines.append(line[1:])
            kinds.append(("+", -1, new_idx))
        elif line.startswith(" "):
            old_idx = len(old_lines)
            new_idx = len(new_lines)
            old_lines.append(line[1:])
            new_lines.append(line[1:])
            kinds.append((" ", old_idx, new_idx))
        else:
            kinds.append(("raw", -1, -1))

    if not old_lines and not new_lines:
        return raw_redacted, False

    red_old_doc, old_ambig = readable_diff._redact_document_checked("\n".join(old_lines), suffix=suffix)
    red_new_doc, new_ambig = readable_diff._redact_document_checked("\n".join(new_lines), suffix=suffix)
    if old_ambig or new_ambig:
        return "", True

    red_old = red_old_doc.split("\n") if old_lines else []
    red_new = red_new_doc.split("\n") if new_lines else []
    raw_redacted_lines = raw_redacted.split("\n")
    out: list[str] = []
    for idx, (kind, o_idx, n_idx) in enumerate(kinds):
        if kind == "-":
            out.append("-" + red_old[o_idx])
        elif kind == "+":
            out.append("+" + red_new[n_idx])
        elif kind == " ":
            if red_old[o_idx] != red_new[n_idx]:
                return "", True
            out.append(" " + red_new[n_idx])
        else:
            out.append(raw_redacted_lines[idx] if idx < len(raw_redacted_lines) else "")
    return "\n".join(out), False


def _readable_wire_bytes(
    files: list[dict[str, Any]],
    truncated: bool,
    *,
    task_ref: str = "",
    role: str = "",
    card_id: str | None = None,
) -> int:
    if task_ref or role or card_id:
        payload: dict[str, Any] = {
            "ok": True,
            "taskRef": task_ref,
            "role": role,
            "mode": "readable",
            **({"cardId": card_id} if card_id else {}),
            "truncated": bool(truncated),
            "files": files,
        }
    else:
        payload = {"files": files, "truncated": bool(truncated)}
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _redact_readable_files_bounded(
    files: list[dict[str, Any]],
    *,
    initial_truncated: bool = False,
    task_ref: str = "",
    role: str = "",
    card_id: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    if not isinstance(files, list):
        raise ValueError("invalid_readable_diff_files")
    truncated = bool(initial_truncated) or (len(files) > readable_diff.MAX_FILES)
    sanitized: list[dict[str, Any]] = []
    total_rows = 0

    for item in files[:readable_diff.MAX_FILES]:
        if not isinstance(item, dict):
            raise ValueError("invalid_readable_diff_item")
        raw_path = str(item.get("path") or "")
        suffix = Path(raw_path).suffix.casefold()
        display_path = readable_diff.redact(raw_path)
        status = str(item.get("status") or "modified")
        item_truncated = bool(item.get("truncated", False))

        raw_unified = str(item.get("unified") or "")
        unified_text, unified_ambig = _redact_unified_diff_doc(raw_unified, suffix)

        raw_rows = item.get("rows") if isinstance(item.get("rows"), list) else []
        old_row_texts: list[str] = []
        new_row_texts: list[str] = []
        row_slots: list[tuple[Any, int | None, Any, int | None]] = []
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            old_val = row.get("oldText")
            new_val = row.get("newText")
            o_idx = None
            n_idx = None
            if isinstance(old_val, str):
                o_idx = len(old_row_texts)
                old_row_texts.append(old_val)
            if isinstance(new_val, str):
                n_idx = len(new_row_texts)
                new_row_texts.append(new_val)
            row_slots.append((row.get("oldNumber"), o_idx, row.get("newNumber"), n_idx))

        red_old_rows, old_rows_ambig = readable_diff._redact_document_checked(
            "\n".join(old_row_texts), suffix=suffix
        )
        red_new_rows, new_rows_ambig = readable_diff._redact_document_checked(
            "\n".join(new_row_texts), suffix=suffix
        )

        omitted = item.get("omittedReason")
        if unified_ambig or old_rows_ambig or new_rows_ambig:
            omitted = "ambiguous_redaction"
            unified_text = ""
            safe_rows: list[dict[str, Any]] = []
            item_truncated = True
        else:
            old_red_list = red_old_rows.split("\n") if old_row_texts else []
            new_red_list = red_new_rows.split("\n") if new_row_texts else []
            safe_rows = []
            for old_no, o_idx, new_no, n_idx in row_slots:
                safe_rows.append({
                    "oldNumber": old_no,
                    "oldText": old_red_list[o_idx] if o_idx is not None else None,
                    "newNumber": new_no,
                    "newText": new_red_list[n_idx] if n_idx is not None else None,
                })

        remaining_rows = max(0, readable_diff.MAX_ROWS - total_rows)
        if len(safe_rows) > remaining_rows:
            safe_rows = safe_rows[:remaining_rows]
            item_truncated = True

        candidate = {
            "path": display_path,
            "status": status,
            "unified": unified_text,
            "rows": safe_rows,
            "truncated": item_truncated,
            **{key: item[key] for key in ("additions", "deletions")
               if type(item.get(key)) is int and item[key] >= 0},
            **({"omittedReason": omitted} if isinstance(omitted, str) and omitted in readable_diff.OMISSION_REASONS else {}),
        }
        fitted = readable_diff.fit_readable_file(
            candidate,
            lambda item: _readable_wire_bytes(
                [*sanitized, item], truncated or item["truncated"],
                task_ref=task_ref, role=role, card_id=card_id,
            ) <= readable_diff.MAX_DIFF_BYTES,
        )
        if fitted is None:
            truncated = True
            break
        sanitized.append(fitted)
        total_rows += len(fitted["rows"])
        truncated |= fitted["truncated"]

    while sanitized and _readable_wire_bytes(
        sanitized,
        truncated,
        task_ref=task_ref,
        role=role,
        card_id=card_id,
    ) > readable_diff.MAX_DIFF_BYTES:
        sanitized.pop()
        truncated = True

    return sanitized, truncated


def _redact_readable_files(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sanitized, _ = _redact_readable_files_bounded(files)
    return sanitized


def _host_configs_from_snapshot(
    snapshot: dict[str, Any] | None,
    *,
    online: bool,
    mark_unverified: bool = True,
) -> dict[str, Any]:
    if not isinstance(snapshot, dict):
        if mark_unverified:
            return {
                host: {
                    "present": True,
                    "unverified": True,
                    "reason": "只读快照不可用，本机宿主自检未执行（待核验）",
                }
                for host in ops_engine.ALL_HOSTS
            }
        return {host: None for host in ops_engine.ALL_HOSTS}
    by_id: dict[str, dict[str, Any]] = {}
    for row in snapshot.get("bindingSessions") or []:
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            by_id[row["id"]] = row
    configs: dict[str, Any] = {}
    hosts = (*ops_engine.ALL_HOSTS, "zcode") if "zcode" in by_id else ops_engine.ALL_HOSTS
    for host in hosts:
        row = by_id.get(host)
        if not row or str(row.get("state") or "") == "unbound":
            if mark_unverified:
                configs[host] = {
                    "present": True,
                    "unverified": True,
                    "reason": "只读快照未包含该端已登记绑定（未核验本机宿主配置与进程）",
                }
            else:
                configs[host] = None
            continue
        state_val = str(row.get("state") or "")
        cfg: dict[str, Any] = {
            "present": True,
            "pipe_ok": bool(online),
            "binding_verified": state_val == "verified",
        }
        if mark_unverified:
            cfg["unverified"] = True
            cfg["reason"] = f"仅来自只读快照视图（绑定状态：{state_val}；未核验本机宿主配置与进程）"
        configs[host] = cfg
    return configs


_SAFE_PENDING_REL_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]{1,128}$")
_SAFE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,96}$")
_SAFE_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_PENDING_DRAFT_MAX_ITEMS = 8
_PENDING_DRAFT_FIELDS = (
    "requestId",
    "title",
    "scope",
    "leadRole",
    "planSummary",
    "exclusivePaths",
    "modelOverrides",
    "effortOverrides",
    "executionModes",
    "blueprintDigest",
    "sourceOrigin",
    "expiresAt",
)


def _load_optional_trisession_module(module_name: str):
    full_name = f"trisession.{module_name}"
    mod = sys.modules.get(full_name)
    if mod is not None:
        return mod
    try:
        return importlib.import_module(full_name)
    except ImportError:
        return None


def _call_with_supported_kwargs(fn: Callable[..., Any], **kwargs: Any) -> Any:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn()
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(**filtered)


def _is_safe_project_rel_path(value: object) -> bool:
    if not isinstance(value, str):
        return False
    p = value.strip()
    if (
        not p
        or p.startswith("/")
        or "\\" in p
        or ":" in p
        or not _SAFE_PENDING_REL_PATH_RE.fullmatch(p)
    ):
        return False
    return all(part not in ("", ".", "..") for part in p.split("/"))


def _clean_text_bounded(value: object, *, max_chars: int) -> str:
    if not isinstance(value, str):
        return ""
    norm = value.replace("\r\n", "\n").replace("\r", "\n")
    redacted = readable_diff.redact_secrets_only(norm)
    cleaned = "".join(
        ch for ch in redacted
        if ch == "\n" or not unicodedata.category(ch).startswith("C")
    ).strip()
    if len(cleaned) > max_chars:
        return cleaned[: max(1, max_chars - 1)].rstrip() + "…"
    return cleaned


def _sanitize_pending_draft_item(
    raw: Any,
    *,
    now: float,
    project_filter: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    req_id = str(raw.get("requestId") or raw.get("request_id") or "").strip().lower()
    if not DRAFT_ID.fullmatch(req_id):
        return None
    expires_raw = raw.get("expiresAt") if "expiresAt" in raw else raw.get("expires_at")
    if isinstance(expires_raw, bool) or not isinstance(expires_raw, (int, float)):
        return None
    expires_at = float(expires_raw)
    if not math.isfinite(expires_at) or expires_at <= now:
        return None

    draft_inner = raw.get("draft") if isinstance(raw.get("draft"), Mapping) else {}
    raw_proj = raw.get("projectId") or raw.get("project_id") or draft_inner.get("projectId")
    item_project = raw_proj.strip() if isinstance(raw_proj, str) and raw_proj.strip() else project_store.DEFAULT_PROJECT_ID
    if not project_store._PROJECT_ID_RE.fullmatch(item_project) or (project_filter and item_project != project_filter):
        return None

    title_raw = raw.get("title") or draft_inner.get("title") or ""
    scope_raw = raw.get("scope") or draft_inner.get("scope") or ""
    lead_raw = str(raw.get("leadRole") or draft_inner.get("leadRole") or "codex").strip().lower()
    lead_role = lead_raw if lead_raw in lead_router.CONTROLLERS else "codex"

    # Build bounded planSummary + project-relative-only exclusivePaths without leaking High card metadata.
    plan_summary: dict[str, str] = {}
    ep_out: dict[str, list[str]] = {}

    raw_ps = raw.get("planSummary")
    if isinstance(raw_ps, Mapping):
        for role_k, desc_v in list(raw_ps.items())[:len(EXTENDED_SHARED_ROLE_NAMES)]:
            rk = str(role_k or "").strip().lower()
            if rk in EXTENDED_SHARED_ROLE_NAMES:
                plan_summary[rk] = _clean_text_bounded(str(desc_v or ""), max_chars=200)
    elif isinstance(raw_ps, str) and raw_ps.strip():
        plan_summary["_summary"] = _clean_text_bounded(raw_ps, max_chars=200)

    raw_plan = raw.get("plan") if isinstance(raw.get("plan"), (Mapping, list)) else draft_inner.get("plan")
    if not plan_summary and isinstance(raw_plan, Mapping):
        for role_k, desc_v in list(raw_plan.items())[:len(EXTENDED_SHARED_ROLE_NAMES)]:
            rk = str(role_k or "").strip().lower()
            if rk in EXTENDED_SHARED_ROLE_NAMES:
                plan_summary[rk] = _clean_text_bounded(str(desc_v or ""), max_chars=200)
    elif isinstance(raw_plan, list):
        for entry in raw_plan[:len(EXTENDED_SHARED_ROLE_NAMES)]:
            if not isinstance(entry, Mapping):
                continue
            rk = str(entry.get("participant") or entry.get("role") or "").strip().lower()
            if rk not in EXTENDED_SHARED_ROLE_NAMES:
                continue
            if rk not in plan_summary:
                plan_summary[rk] = _clean_text_bounded(
                    str(entry.get("task_role") or entry.get("deliverable") or ""),
                    max_chars=200,
                )
            raw_ep_list = entry.get("exclusive_paths") or entry.get("exclusivePaths")
            if isinstance(raw_ep_list, list):
                safe_paths = [
                    readable_diff.redact_secrets_only(p.strip())
                    for p in raw_ep_list[:8]
                    if _is_safe_project_rel_path(p)
                ]
                if safe_paths:
                    ep_out[rk] = safe_paths

    raw_ep_map = raw.get("exclusivePaths") if isinstance(raw.get("exclusivePaths"), Mapping) else draft_inner.get("exclusivePaths")
    if isinstance(raw_ep_map, Mapping):
        for role_k, paths_v in list(raw_ep_map.items())[:len(EXTENDED_SHARED_ROLE_NAMES)]:
            rk = str(role_k or "").strip().lower()
            if rk not in EXTENDED_SHARED_ROLE_NAMES or not isinstance(paths_v, list):
                continue
            safe_paths = [
                readable_diff.redact_secrets_only(p.strip())
                for p in paths_v[:8]
                if _is_safe_project_rel_path(p)
            ]
            if safe_paths:
                ep_out[rk] = safe_paths

    raw_mo = raw.get("modelOverrides") if isinstance(raw.get("modelOverrides"), Mapping) else draft_inner.get("modelOverrides")
    mo_out: dict[str, str] = {}
    if isinstance(raw_mo, Mapping):
        for role_k, mid_v in list(raw_mo.items())[:len(EXTENDED_SHARED_ROLE_NAMES)]:
            rk = str(role_k or "").strip().lower()
            if rk in EXTENDED_SHARED_ROLE_NAMES and isinstance(mid_v, str):
                ms = mid_v.strip()
                if ms and not ms.startswith("-") and _SAFE_MODEL_ID_RE.fullmatch(ms):
                    mo_out[rk] = ms

    efforts = raw.get("effortOverrides", draft_inner.get("effortOverrides"))
    eo_out = {
        role: value for role, value in efforts.items()
        if role in mo_out and isinstance(value, str) and value in model_probe.REASONING_EFFORTS
    } if isinstance(efforts, Mapping) else {}
    bp_digest_raw = str(raw.get("blueprintDigest") or draft_inner.get("blueprintDigest") or "").strip().lower()
    bp_digest = bp_digest_raw if re.fullmatch(r"[0-9a-f]{64}", bp_digest_raw) else ""

    src_raw = str(raw.get("sourceOrigin") or raw.get("source") or "workbench").strip()
    source_origin = _clean_text_bounded(src_raw, max_chars=64) or "workbench"
    requested_modes = raw.get("executionModes", draft_inner.get("executionModes"))
    modes = {role: mode for role, mode in requested_modes.items()
             if role in EXECUTION_MODE_ROLES and mode in ("cli", "desktop")} if isinstance(requested_modes, Mapping) else {}

    return {
        "requestId": req_id,
        "projectId": item_project,
        "title": _clean_text_bounded(title_raw, max_chars=160),
        "scope": _clean_text_bounded(scope_raw, max_chars=600),
        "leadRole": lead_role,
        "planSummary": plan_summary,
        "exclusivePaths": ep_out,
        "modelOverrides": mo_out,
        "effortOverrides": eo_out,
        **({"executionModes": modes} if modes else {}),
        "blueprintDigest": bp_digest,
        "sourceOrigin": source_origin,
        "expiresAt": expires_at,
    }


def make_handler(
    state: WindowState | SharedWindowState | None,
    demo: bool,
    *,
    shared: bool = False,
    draft_call=None,
    deployment_id="",
    shared_config_dir: Path | None = None,
    workbench_db_path: Path | str | None = None,
    user_profile_path: Path | None = None,
    legacy_workbench_root: Path | None = None,
    event_bus: chat_events.ChatEventBus | None = None,
    readable_diff_fn=None,
    diff_repo_resolver=None,
    lead_planner=None,
    lead_discusser=None,
    lead_synthesizer=None,
    enable_local_lead_cli: bool = False,
    lead_cli_pins: Mapping[str, Any] | None = None,
    bakeoff_proposals_provider: Callable[..., dict[str, Any]] | None = None,
    lead_request_budget_sec: float = 25.0,
    quotas_provider=None,
    registration_provider=None,
    review_runner_fn=None,
    ops_provider=None,
    cc_switch_dir: Path | None = None,
    provider_switch_store: cc_switch_engine.SwitchQueueStore | None = None,
    pending_drafts_provider=None,
    models_provider=None,
    quota_pools_provider=None,
    conclusions_provider=None,
    sse_heartbeat_sec: float = 5.0,
    cli_token: str = "",
    stop_event: threading.Event | None = None,
    credential_dialog_launcher: Callable[[str, Path | None], dict[str, Any]] | None = None,
):
    bus = event_bus or chat_events.ChatEventBus()
    server_epoch = f"ep-{os.getpid()}-{secrets.token_hex(6)}"
    bus_cond = threading.Condition()
    db_lock = threading.Lock()
    reviews_lock = threading.Lock()
    policy_lock = threading.Lock()
    login_lock = threading.RLock()
    kimi_auto_lock = threading.Lock()
    kimi_auto_last_attempt = -float("inf")
    login_children: dict[str, tuple[str, subprocess.Popen, bytes | None, _LoginCapture | None,
                                    tuple[str | None, str | None]]] = {}
    kimi_login: dict[str, Any] = {}
    kimi_confirmation: dict[str, Any] = {}
    blueprint_lock = threading.RLock()
    gate_lock = threading.RLock()
    lead_session_lock = threading.RLock()
    lead_session_cache: dict[tuple[str, str, str, str, str | None], dict[str, str]] = {}
    lead_discussion_states: dict[str, dict[str, Any]] = {}
    production_blueprints = shared_config_dir is not None and str(deployment_id).startswith("DEP-SIX-PROD-")
    stored_reviews: list[dict[str, Any]] = []
    pending_policies: list[dict[str, Any]] = []
    sse_stop = stop_event or threading.Event()
    db_state: dict[str, Any] = {
        "path": Path(workbench_db_path) if workbench_db_path is not None else None,
        "tmpdir": None,
        "ready": False,
    }
    if provider_switch_store is not None:
        switch_queue = provider_switch_store
    elif db_state["path"] is not None:
        switch_queue = cc_switch_engine.SwitchQueueStore(db_state["path"].parent / "provider-switches.json")
    else:
        safe_dep = re.sub(r"[^A-Za-z0-9._-]", "_", str(deployment_id or os.getpid()).strip() or "local")
        switch_queue = cc_switch_engine.SwitchQueueStore(
            Path(tempfile.gettempdir()) / "teamup-workbench" / f"provider-switches-{safe_dep}.json"
        )
    telemetry_lock = threading.Lock()
    reconcile_lock = threading.Lock()
    telemetry_state: dict[str, Any] = {
        "last_snap_sig": "",
        "recorded_coord_ids": set(),
        "recorded_coord_order": deque(),
        "committed_ids": set(),
        "committed_order": deque(),
        "verify_hook_states": {},
        "verify_hook_epochs": {},
    }

    def _mark_seen_bounded(set_key: str, order_key: str, item_key: str, *, maxlen: int = 2048) -> bool:
        with telemetry_lock:
            seen = telemetry_state[set_key]
            if item_key in seen:
                return False
            order = telemetry_state[order_key]
            if len(order) >= maxlen:
                oldest = order.popleft()
                seen.discard(oldest)
            seen.add(item_key)
            order.append(item_key)
            return True

    def _open_wb_db() -> sqlite3.Connection:
        if db_state["path"] is None:
            tmpdir = tempfile.TemporaryDirectory(prefix="teamup-wb-")
            weakref.finalize(bus, tmpdir.cleanup)
            db_state["tmpdir"] = tmpdir
            db_state["path"] = Path(tmpdir.name) / "workbench.sqlite3"
        path = db_state["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=5.0)
        if not db_state["ready"]:
            project_store.ensure_schema(conn)
            usage_telemetry.ensure_schema(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS lead_discussion_state ("
                "scope_key TEXT PRIMARY KEY, "
                "state_json TEXT NOT NULL, "
                "state_seq INTEGER NOT NULL DEFAULT 0, "
                "turn_count INTEGER NOT NULL DEFAULT 0, "
                "updated_at INTEGER NOT NULL)"
            )
            disc_cols = {row[1] for row in conn.execute("PRAGMA table_info(lead_discussion_state)").fetchall()}
            if "state_seq" not in disc_cols:
                conn.execute("ALTER TABLE lead_discussion_state ADD COLUMN state_seq INTEGER NOT NULL DEFAULT 0")
            if "turn_count" not in disc_cols:
                conn.execute("ALTER TABLE lead_discussion_state ADD COLUMN turn_count INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workbench_blueprints ("
                "blueprint_id TEXT PRIMARY KEY, "
                "project_id TEXT NOT NULL, "
                "task_ref TEXT NOT NULL DEFAULT '', "
                "revision INTEGER NOT NULL, "
                "blueprint_json TEXT NOT NULL, "
                "updated_at INTEGER NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workbench_host_modes (role TEXT PRIMARY KEY, mode TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workbench_draft_modes (request_id TEXT PRIMARY KEY, modes_json TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workbench_gate_states ("
                "task_ref TEXT NOT NULL, "
                "gate_id TEXT NOT NULL, "
                "status TEXT NOT NULL, "
                "review_round INTEGER NOT NULL DEFAULT 0, "
                "max_review_rounds INTEGER NOT NULL DEFAULT 2, "
                "comments_json TEXT NOT NULL DEFAULT '[]', "
                "updated_at INTEGER NOT NULL, "
                "PRIMARY KEY (task_ref, gate_id))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workbench_gate_decisions ("
                "task_ref TEXT NOT NULL, "
                "gate_id TEXT NOT NULL, "
                "idempotency_key TEXT NOT NULL, "
                "request_hash TEXT NOT NULL, "
                "response_json TEXT NOT NULL, "
                "created_at INTEGER NOT NULL, "
                "PRIMARY KEY (task_ref, gate_id, idempotency_key))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workbench_role_models ("
                "role TEXT PRIMARY KEY, "
                "model_id TEXT NOT NULL, "
                "effort TEXT, "
                "updated_at INTEGER NOT NULL)"
            )
            if "effort" not in {row[1] for row in conn.execute("PRAGMA table_info(workbench_role_models)")}:
                conn.execute("ALTER TABLE workbench_role_models ADD COLUMN effort TEXT")
            conn.commit()
            if user_profile_path is not None:
                try:
                    result = user_profile.seed(conn, path, user_profile_path, legacy_root=legacy_workbench_root)
                    if result == "legacy_untrusted":
                        print("Team Up profile seed skipped unprotected legacy workbench", file=sys.stderr)
                except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                    print(f"Team Up profile seed failed: {type(exc).__name__}", file=sys.stderr)
                try:
                    user_profile.seed_history(conn, path)
                except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                    print(f"Team Up history seed failed: {type(exc).__name__}", file=sys.stderr)
            db_state["ready"] = True
        return conn

    def _synchronize_user_profile(conn):
        if user_profile_path is not None:
            try:
                user_profile.synchronize(conn, user_profile_path)
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                print(f"Team Up profile write failed: {type(exc).__name__}", file=sys.stderr)


    def _sanitize_disc_state_dict(state_obj: Any) -> dict[str, Any]:
        if not isinstance(state_obj, dict):
            return {"dispatchLocked": False, "constraints": [], "pinnedGoal": ""}
        return {
            "dispatchLocked": bool(state_obj.get("dispatchLocked")),
            "constraints": [
                lead_router.sanitize_draft_text(x, max_chars=200)
                for x in (state_obj.get("constraints") or [])
                if isinstance(x, str) and x.strip()
            ][:24],
            "pinnedGoal": lead_router.sanitize_draft_text(state_obj.get("pinnedGoal") or "", max_chars=120),
        }

    def _read_disc_state_locked(scope_key: str) -> tuple[int, int, dict[str, Any] | None]:
        cached = lead_discussion_states.get(scope_key)
        if isinstance(cached, dict) and isinstance(cached.get("state"), dict):
            return (
                int(cached.get("stateSeq") or 0),
                int(cached.get("turnCount") or 0),
                _sanitize_disc_state_dict(cached["state"]),
            )
        if not (shared or db_state["path"] is not None):
            return 0, 0, None
        with db_lock, closing(_open_wb_db()) as conn:
            row = conn.execute(
                "SELECT state_json, state_seq, turn_count FROM lead_discussion_state WHERE scope_key = ?",
                (scope_key,),
            ).fetchone()
        if not row or not row[0]:
            return 0, 0, None
        parsed = json.loads(row[0])
        if isinstance(parsed, dict):
            clean = _sanitize_disc_state_dict(parsed)
            seq_val = int(row[1] or 0)
            tc_val = int(row[2] or 0)
            if len(lead_discussion_states) >= 128 and scope_key not in lead_discussion_states:
                lead_discussion_states.pop(next(iter(lead_discussion_states)))
            lead_discussion_states[scope_key] = {"stateSeq": seq_val, "turnCount": tc_val, "state": clean}
            return seq_val, tc_val, clean
        return 0, 0, None

    def _write_disc_state_locked(scope_key: str, clean_state: dict[str, Any], *, state_seq: int, turn_count: int) -> None:
        if shared or db_state["path"] is not None:
            with db_lock, closing(_open_wb_db()) as conn:
                conn.execute(
                    "INSERT INTO lead_discussion_state(scope_key, state_json, state_seq, turn_count, updated_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(scope_key) DO UPDATE SET "
                    "state_json=excluded.state_json, state_seq=excluded.state_seq, "
                    "turn_count=excluded.turn_count, updated_at=excluded.updated_at "
                    "WHERE lead_discussion_state.state_seq <= excluded.state_seq",
                    (
                        scope_key,
                        json.dumps(clean_state, ensure_ascii=False),
                        int(state_seq),
                        int(turn_count),
                        int(time.time() * 1000),
                    ),
                )
                conn.commit()
        if len(lead_discussion_states) >= 128 and scope_key not in lead_discussion_states:
            lead_discussion_states.pop(next(iter(lead_discussion_states)))
        lead_discussion_states[scope_key] = {
            "stateSeq": int(state_seq),
            "turnCount": int(turn_count),
            "state": dict(clean_state),
        }

    def _begin_disc_state_ingress(
        scope_key: str,
        messages_list: list[dict[str, str]],
        client_disc_state: dict[str, Any] | None,
        *,
        has_explicit_disc_id: bool,
    ) -> tuple[int, dict[str, Any] | None, dict[str, Any], dict[str, Any]]:
        user_turn_count = sum(1 for m in messages_list if m["role"] == "user")
        with lead_session_lock:
            _assert_discussion_owner_locked(scope_key)
            cur_seq, cur_turn_count, cur_state = _read_disc_state_locked(scope_key)
            is_fresh_turn1 = (
                (has_explicit_disc_id and cur_state is None)
                or (
                    not has_explicit_disc_id
                    and len(messages_list) == 1
                    and (cur_state is None or (cur_turn_count <= 1 and not cur_state.get("dispatchLocked")))
                )
            )
            if is_fresh_turn1:
                effective_prior: dict[str, Any] | None = None
                next_turn_count = max(1, user_turn_count)
            else:
                if cur_state is not None:
                    effective_prior = dict(cur_state)
                elif client_disc_state is not None:
                    prior_user_turns = [t["content"] for t in messages_list[:-1] if t["role"] == "user"]
                    window_locked = lead_router._is_dispatch_locked(prior_user_turns)
                    window_constraints = lead_router._extract_constraints_from_turns(
                        prior_user_turns, prior_constraints=client_disc_state.get("constraints") or ()
                    )
                    effective_prior = {
                        "dispatchLocked": bool(client_disc_state.get("dispatchLocked")) or window_locked,
                        "constraints": window_constraints,
                        "pinnedGoal": str(client_disc_state.get("pinnedGoal") or "")[:120],
                    }
                else:
                    effective_prior = None
                next_turn_count = max(cur_turn_count, user_turn_count)

            folded = lead_router.advance_discussion_state(effective_prior, messages_list)
            prior_was_locked = bool(effective_prior.get("dispatchLocked")) if isinstance(effective_prior, dict) else False
            client_seq = (client_disc_state or {}).get("stateSeq")
            stale_unlock = client_seq != cur_seq and (
                client_seq is not None or user_turn_count <= cur_turn_count
            )
            if prior_was_locked and stale_unlock:
                folded["dispatchLocked"] = True
            ingress_seq = cur_seq + 1
            # Fail closed on ingress: immediately persist any pause/lock and extracted constraints,
            # while holding an attempted unlock locked until the model turn completes without timeout/supersede.
            ingress_state = _sanitize_disc_state_dict({
                "dispatchLocked": bool(folded["dispatchLocked"]) or prior_was_locked,
                "constraints": folded["constraints"],
                "pinnedGoal": folded["pinnedGoal"],
            })
            _write_disc_state_locked(scope_key, ingress_state, state_seq=ingress_seq, turn_count=next_turn_count)
            return ingress_seq, effective_prior, folded, ingress_state

    def _is_discussion_locked_any_scope(disc_id: str) -> bool:
        clean_id = str(disc_id or "").strip()
        if not clean_id:
            return False
        suffix = f"|{clean_id}"
        with lead_session_lock:
            for sk, entry in lead_discussion_states.items():
                if sk.endswith(suffix) and isinstance(entry, dict):
                    st = entry.get("state")
                    if isinstance(st, dict) and st.get("dispatchLocked"):
                        return True
            if not (shared or db_state["path"] is not None):
                return False
            with db_lock, closing(_open_wb_db()) as conn:
                rows = conn.execute(
                    "SELECT scope_key, state_json FROM lead_discussion_state WHERE scope_key LIKE ?",
                    (f"%{suffix}",),
                ).fetchall()
            for sk, raw_json in rows:
                if str(sk or "").endswith(suffix) and raw_json:
                    parsed = json.loads(raw_json)
                    if isinstance(parsed, dict) and parsed.get("dispatchLocked"):
                        return True
        return False

    def _snapshot_disc_states(
        *,
        project_id: str | None = None,
        task_id: str | None = None,
    ) -> list[dict[str, Any]]:
        collected: dict[str, tuple[int, dict[str, Any]]] = {}
        with lead_session_lock:
            for sk, entry in lead_discussion_states.items():
                if isinstance(entry, dict) and isinstance(entry.get("state"), dict):
                    collected[sk] = (int(entry.get("stateSeq") or 0), _sanitize_disc_state_dict(entry["state"]))
            if shared or db_state["path"] is not None:
                try:
                    with db_lock, closing(_open_wb_db()) as conn:
                        for sk, raw_json, seq_val in conn.execute(
                            "SELECT scope_key, state_json, state_seq FROM lead_discussion_state"
                        ).fetchall():
                            if not sk or not raw_json:
                                continue
                            parsed = json.loads(raw_json)
                            if isinstance(parsed, dict):
                                sq = int(seq_val or 0)
                                prev_e = collected.get(str(sk))
                                if prev_e is None or sq >= prev_e[0]:
                                    collected[str(sk)] = (sq, _sanitize_disc_state_dict(parsed))
                except Exception:
                    pass
        out: list[dict[str, Any]] = []
        for sk, (sq, st) in collected.items():
            parts = sk.split("|", 2)
            if len(parts) != 3:
                continue
            sp_proj, sp_tid, sp_disc = parts
            if project_id and sp_proj != project_id:
                continue
            if task_id and sp_tid and sp_tid != task_id:
                continue
            out.append({
                "projectId": sp_proj,
                "taskId": sp_tid,
                "discussionId": sp_disc,
                "stateSeq": sq,
                "discussionState": {**st, "discussionId": sp_disc, "stateSeq": sq},
            })
        return out

    def _finalize_disc_state(
        scope_key: str,
        ingress_seq: int,
        result_state: Any,
    ) -> tuple[int, dict[str, Any], bool]:
        with lead_session_lock:
            _assert_discussion_owner_locked(scope_key)
            latest_seq, latest_tc, latest_state = _read_disc_state_locked(scope_key)
            if latest_seq > ingress_seq and latest_state is not None:
                return latest_seq, latest_state, True
            clean_state = _sanitize_disc_state_dict(result_state)
            final_seq = ingress_seq + int(
                bool((latest_state or {}).get("dispatchLocked")) != clean_state["dispatchLocked"]
            )
            _write_disc_state_locked(scope_key, clean_state, state_seq=final_seq, turn_count=latest_tc)
            return final_seq, clean_state, False

    def _parse_client_discussion_state(raw: Any) -> dict[str, Any] | None:
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ValueError("invalid_discussion_state")
        out: dict[str, Any] = {}
        state_seq = raw.get("stateSeq")
        if type(state_seq) is int and state_seq > 0:
            out["stateSeq"] = state_seq
        if "dispatchLocked" in raw:
            if not isinstance(raw["dispatchLocked"], bool):
                raise ValueError("invalid_discussion_state")
            out["dispatchLocked"] = raw["dispatchLocked"]
        if "constraints" in raw:
            rc = raw["constraints"]
            if not isinstance(rc, list) or len(rc) > 32 or any(not isinstance(x, str) for x in rc):
                raise ValueError("invalid_discussion_state")
            cleaned_c: list[str] = []
            for x in rc:
                sx = lead_router.sanitize_draft_text(x, max_chars=200)
                if sx and sx not in cleaned_c:
                    cleaned_c.append(sx)
            out["constraints"] = cleaned_c[:24]
        if "pinnedGoal" in raw:
            pg = raw["pinnedGoal"]
            if pg is not None and not isinstance(pg, str):
                raise ValueError("invalid_discussion_state")
            if isinstance(pg, str):
                out["pinnedGoal"] = lead_router.sanitize_draft_text(pg, max_chars=120)
        return out

    def _canonical_task_ref(raw_tid: str) -> str:
        tok = str(raw_tid or "").strip()
        if re.fullmatch(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", tok):
            return _public_ref("TASK", tok)
        return tok

    def _task_id_candidates(raw_tid: str) -> tuple[str, ...]:
        tok = str(raw_tid or "").strip()
        if not tok:
            return ()
        base = tok[5:].strip() if tok.lower().startswith("live:") else tok
        canon = _canonical_task_ref(base)
        cands: list[str] = []
        for item in (base, canon, f"live:{base}", f"live:{canon}", tok):
            if item and item not in cands:
                cands.append(item)
        return tuple(cands)

    def _resolve_effective_task_project(conn: sqlite3.Connection, raw_tid: str, fallback_project_id: str) -> str:
        cands = _task_id_candidates(raw_tid)
        if not cands:
            return fallback_project_id
        placeholders = ",".join("?" for _ in cands)
        st_rows = conn.execute(
            f"""
            SELECT w.task_id, w.project_id
            FROM workbench_task_state w
            JOIN projects p ON p.project_id = w.project_id
            WHERE w.task_id IN ({placeholders}) AND w.deleted = 0 AND p.archived = 0
            """,
            cands,
        ).fetchall()
        by_tid = {str(r[0]): str(r[1]) for r in st_rows if r and r[0] and r[1]}
        for key in cands:
            if key in by_tid:
                return by_tid[key]
        tp_rows = conn.execute(
            f"""
            SELECT tp.task_id, tp.project_id
            FROM task_projects tp
            JOIN projects p ON p.project_id = tp.project_id
            WHERE tp.task_id IN ({placeholders}) AND p.archived = 0
            """,
            cands,
        ).fetchall()
        tp_by_tid = {str(r[0]): str(r[1]) for r in tp_rows if r and r[0] and r[1]}
        for key in cands:
            if key in tp_by_tid:
                return tp_by_tid[key]
        return fallback_project_id

    def _assert_discussion_owner_locked(scope_key: str) -> None:
        project_id, task_id, _ = scope_key.split("|", 2)
        if task_id and (shared or db_state["path"] is not None):
            with db_lock, closing(_open_wb_db()) as conn:
                if _resolve_effective_task_project(conn, task_id, project_id) != project_id:
                    raise ValueError("project_id_mismatch")

    def _move_discussions_locked(conn: sqlite3.Connection, task_id: str, target: str) -> None:
        # Changing the primary key preserves the exact persisted pause state and sequence.
        # A conflicting scope aborts the entire move instead of discarding either lock.
        for candidate in _task_id_candidates(task_id):
            conn.execute(
                "UPDATE lead_discussion_state SET scope_key=? || substr(scope_key,instr(scope_key,'|')) "
                "WHERE instr(scope_key,'|')>0 AND substr(scope_key,instr(scope_key,'|')+1,length(?)+1)=? "
                "AND substr(scope_key,1,instr(scope_key,'|')-1)<>?",
                (target, candidate, candidate + "|", target),
            )

    def _move_discussion_caches_locked(task_id: str, target: str) -> None:
        candidates = _task_id_candidates(task_id)
        for scope in list(lead_discussion_states):
            project, tid, disc = scope.split("|", 2)
            if tid in candidates and project != target:
                lead_discussion_states[f"{target}|{tid}|{disc}"] = lead_discussion_states.pop(scope)
        for key in list(lead_session_cache):
            if key[1] in candidates and key[0] != target:
                lead_session_cache[(target, *key[1:])] = lead_session_cache.pop(key)

    def _record_backend_telemetry(**kwargs) -> None:
        if not (shared or db_state["path"] is not None):
            return
        try:
            with db_lock, closing(_open_wb_db()) as conn:
                if kwargs.get("task_id") and kwargs.get("source") == "protected_backend":
                    kwargs["project_id"] = _resolve_effective_task_project(
                        conn, kwargs["task_id"], kwargs.get("project_id") or project_store.DEFAULT_PROJECT_ID
                    )
                usage_telemetry.record_event(conn, strict=False, **kwargs)
                conn.commit()
        except Exception:
            pass

    def _resolve_lead_cli_pins() -> Mapping[str, Any] | None:
        if isinstance(lead_cli_pins, Mapping):
            return lead_cli_pins
        if shared_config_dir is None:
            return None
        cfg_dir = Path(shared_config_dir)
        for candidate, nested_key in (
            (cfg_dir / "lead-cli-pins.json", None),
            (cfg_dir / "headless-runner.json", "cli"),
        ):
            try:
                if candidate.is_file() and verify_protected_path(candidate):
                    loaded = json.loads(candidate.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        sub = loaded.get(nested_key) if nested_key else loaded
                        if isinstance(sub, dict) and any(
                            k in ("codex", "antigravity")
                            and isinstance(v, Mapping)
                            and isinstance(v.get("path"), str)
                            and bool(v["path"].strip())
                            and isinstance(v.get("sha256"), str)
                            and bool(re.fullmatch(r"[0-9a-fA-F]{64}", v["sha256"].strip()))
                            for k, v in sub.items()
                        ):
                            return sub
            except (OSError, ValueError, TypeError):
                continue
        return None

    def _normalize_discuss_turn_text(raw_text: object, *, is_final_user_turn: bool) -> str | None:
        if not isinstance(raw_text, str):
            return None
        norm = raw_text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
        for ch in norm:
            if ch == "\x00":
                return None
            cat = unicodedata.category(ch)
            if cat in ("Cc", "Cs") and ch != "\n":
                return None
        stripped = norm.strip()
        if not stripped:
            return ""
        if is_final_user_turn and len(stripped) > MAX_DRAFT_CHAT_CHARS:
            return None
        if len(stripped) > MAX_DRAFT_CHAT_CHARS:
            return lead_router.sanitize_transcript_text(stripped, max_chars=MAX_DRAFT_CHAT_CHARS)
        return stripped

    def _publish_event(**kwargs) -> dict[str, Any]:
        if kwargs.get("task_id") and (shared or db_state["path"] is not None):
            # Serialize the owner resolution and publish with a concurrent task move.
            with db_lock, closing(_open_wb_db()) as conn:
                kwargs["project_id"] = _resolve_effective_task_project(conn, kwargs["task_id"], kwargs["project_id"])
                ev = bus.publish(**kwargs)
        else:
            ev = bus.publish(**kwargs)
        with bus_cond:
            bus_cond.notify_all()
        return ev

    def _branch_diagnostic(activity):
        for code in (activity.get("reasonCode"), activity.get("wakeDiagnostic")):
            if public_reason(code) or (isinstance(code, str) and re.fullmatch(
                    r"(?:dsh|opencode)_(?:health_unverified|idle_unverified|wake_(?:preflight_failed|unknown|blocked|failed|receipt_overdue))",
                    code)):
                return {"reasonCode": code}
        return {}

    def _task_collect_ready(task, agents):
        history = task.get("historyVerification") or {}
        if not isinstance(agents, list) or history.get("collectReady") is not True:
            return False
        pool = task.get("dispatchPool") or {}
        if pool.get("mode") == "dynamic_pool":
            return pool.get("terminal") is True and (pool.get("counts") or {}).get("green", 0) > 0 and (
                history.get("summaryReady") is True or history.get("historicalAccepted") is True
            )
        phase = (task.get("stage") or {}).get("label")
        if history.get("summaryReady") is not True and phase not in ("待确认验收", "待验收", "已验收"):
            return False
        if not all(isinstance(agent, dict) and type(agent.get("writeRequired")) is bool for agent in agents):
            return False
        writers = [agent for agent in agents if agent.get("writeRequired") is True]
        return bool(writers) and all(
            agent.get("handedBack") is True
            and (agent.get("activity") or {}).get("state") in ("returned", "accepted")
            for agent in writers
        )

    def _collect_snapshot_events(snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Extract deterministic worker claim/handback/block events from a protected snapshot."""
        if not isinstance(snapshot, dict):
            return []
        task_obj = snapshot.get("task")
        raw_task_id = str(task_obj.get("id") or "").strip() if isinstance(task_obj, dict) else ""
        if not raw_task_id:
            return []
        raw_proj = snapshot.get("projectId") or task_obj.get("projectId")
        fallback_proj = (
            raw_proj
            if isinstance(raw_proj, str) and project_store._PROJECT_ID_RE.match(raw_proj)
            else project_store.DEFAULT_PROJECT_ID
        )
        project_id = fallback_proj
        if shared or db_state["path"] is not None:
            try:
                with db_lock, closing(_open_wb_db()) as conn:
                    project_id = _resolve_effective_task_project(conn, raw_task_id, fallback_proj)
            except (sqlite3.Error, OSError):
                return []
        agents = snapshot.get("agents")
        if not isinstance(agents, list):
            return []
        receipt_kind_map = {"claimed": "worker_claimed", "returned": "worker_handback"}
        items: list[dict[str, Any]] = []
        pool = task_obj.get("dispatchPool")
        if isinstance(pool, dict) and pool.get("mode") == "dynamic_pool":
            # Exclude high-frequency liveProgress telemetry from pool_digest to avoid DB/SSE spam.
            stable_pool = dict(pool)
            if isinstance(pool.get("cards"), list):
                stable_pool["cards"] = [
                    {k: v for k, v in card.items() if k != "liveProgress"} if isinstance(card, dict) else card
                    for card in pool["cards"]
                ]
            pool_digest = hashlib.sha256(json.dumps(stable_pool, sort_keys=True, ensure_ascii=False).encode("utf-8"))
            items.append({
                "project_id": project_id,
                "task_id": raw_task_id,
                "sender_role": "workbench",
                "kind": "workbench_sync",
                "text": "",
                "event_id": f"coord:{raw_task_id}:pool:{pool_digest.hexdigest()[:24]}",
            })
            for card in pool.get("cards", ()):
                card_id = card.get("cardId")
                if not isinstance(card_id, str) or not CARD_ID.fullmatch(card_id):
                    continue
                for run in card.get("runs", ()):
                    role, attempt, kind = run.get("role"), run.get("attempt"), run.get("kind")
                    if role not in EXTENDED_SHARED_ROLE_NAMES or type(attempt) is not int or kind not in ("worker", "rescue"):
                        continue
                    run_state = run.get("status")
                    events = []
                    if type(run.get("startedAt")) is int:
                        events.append(("worker_claimed", "已领单"))
                    if run_state in ("passed", "rescued_passed"):
                        events.append(("worker_handback", "已交回"))
                    elif run_state in ("blocked_non_retryable", "rework_failed", "failed_exhausted", "rescue_failed"):
                        events.append(("worker_blocked", "受阻"))
                    for event, label in events:
                        items.append({
                            "project_id": project_id, "task_id": raw_task_id, "sender_role": role,
                            "kind": event, "text": f"{role} {label}（{card_id}）",
                            "event_id": f"coord:{raw_task_id}:card:{card_id}:{kind}:{attempt}:{event}",
                            "meta": {"source": "protected_coordinator_snapshot", "cardId": card_id,
                                     "attempt": attempt, **(_branch_diagnostic(run) if event == "worker_blocked" else {})},
                        })
        phase = (task_obj.get("stage") or {}).get("label")
        wake_state = _TERMINAL_PHASES.get(phase)
        if wake_state is None and _task_collect_ready(task_obj, agents):
            wake_state = "collect_ready"
        if wake_state:
            items.append({
                "project_id": project_id,
                "task_id": raw_task_id,
                "sender_role": "workbench",
                "kind": "workbench_sync",
                "text": "",
                "event_id": f"coord:{raw_task_id}:wait:{wake_state}",
            })
        for agent in agents:
            if not isinstance(agent, dict):
                continue
            agent_id = str(agent.get("id") or "").strip().lower()
            if agent_id not in EXTENDED_SHARED_ROLE_NAMES:
                continue
            assign = agent.get("assignment") if isinstance(agent.get("assignment"), dict) else {}
            cur_att = str(assign.get("currentAttemptId") or "att-unknown").strip() or "att-unknown"
            for rcp in agent.get("receipts") or ():
                if not isinstance(rcp, dict):
                    continue
                ev_kind = receipt_kind_map.get(str(rcp.get("kind") or "").strip())
                if not ev_kind:
                    continue
                pub_ref = str(rcp.get("publicRef") or rcp.get("id") or "").strip()
                att_ref = str(rcp.get("attemptId") or cur_att).strip() or cur_att
                ev_id = f"coord:{raw_task_id}:{agent_id}:{att_ref}:{ev_kind}:{pub_ref or 'none'}"
                label = "已领单" if ev_kind == "worker_claimed" else "已交回"
                items.append({
                    "project_id": project_id,
                    "task_id": raw_task_id,
                    "sender_role": agent_id,
                    "kind": ev_kind,
                    "text": f"{agent_id} {label}（{pub_ref or att_ref}）",
                    "event_id": ev_id,
                    "meta": {
                        "source": "protected_coordinator_snapshot",
                        "receiptRef": pub_ref,
                        "attemptId": att_ref,
                    },
                })
            act = agent.get("activity") if isinstance(agent.get("activity"), dict) else {}
            act_state = str(act.get("state") or "").strip()
            if act_state in ("blocked", "needs-verification"):
                ev_id = f"coord:{raw_task_id}:{agent_id}:{cur_att}:worker_blocked:{act_state}"
                diagnostic = _branch_diagnostic(act)
                if diagnostic:
                    ev_id += ":" + diagnostic["reasonCode"]
                items.append({
                    "project_id": project_id,
                    "task_id": raw_task_id,
                    "sender_role": agent_id,
                    "kind": "worker_blocked",
                    "text": f"{agent_id} 受阻（{act_state}）",
                    "event_id": ev_id,
                    "meta": {
                        "source": "protected_coordinator_snapshot",
                        "attemptId": cur_att,
                        "state": act_state,
                        **diagnostic,
                    },
                })
        return items

    baseline_coord_ids: set[str] = set()
    if draft_call is not None and state is not None and not isinstance(state, SharedWindowState) and not demo:
        try:
            init_snap, _, _ = state.snapshot()
            baseline_coord_ids = {item["event_id"] for item in _collect_snapshot_events(init_snap)}
        except Exception:
            baseline_coord_ids = set()

    def _observe_draft(result: dict[str, Any], *, submit: bool = False) -> None:
        request_id, state = result.get("requestId"), result.get("state")
        if not isinstance(request_id, str) or not DRAFT_ID.fullmatch(request_id) or state not in DRAFT_STATES:
            return
        request_id = request_id.lower()
        raw_tid = result.get("taskId")
        if state == "committed" and (
            not isinstance(raw_tid, str) or not re.fullmatch(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", raw_tid)
        ):
            return
        task_id = _canonical_task_ref(raw_tid) if state == "committed" else ""
        with db_lock, closing(_open_wb_db()) as conn:
            linked = conn.execute(
                "SELECT discussion_id, state FROM telemetry_draft_links WHERE request_id=?", (request_id,)
            ).fetchone()
            if not (submit or linked):
                return
            discussion_id = linked[0] if linked else ""
            meta = {"discussionId": discussion_id} if discussion_id else {}
            accepted = state == "committed" and result.get("taskAccepted") is True
            cancelled = state == "committed" and result.get("taskCancelled") is True
            failed = state == "committed" and result.get("taskFailure") in _TASK_FAILURE_CODES
            if linked and linked[1] in ("completed", "cancelled", "failed"):
                return
            if state in ("pending", "queued", "committed") or submit:
                ok = state in ("pending", "queued", "committed")
                usage_telemetry.record_event(conn, strict=False, category="draft", action="propose",
                                             task_id=task_id, outcome="ok" if ok else "blocked",
                                             reason_code="" if ok else state, meta=meta,
                                             source="protected_backend", entity_id=request_id,
                                             dedup_key=f"draft_propose:{request_id}")
            if task_id:
                usage_telemetry.record_event(conn, strict=False, category="draft", action="committed",
                                             task_id=task_id, outcome="ok", meta=meta,
                                             source="protected_backend", entity_id=task_id,
                                             dedup_key=f"task_committed:{task_id}")
                usage_telemetry.backfill_task_discussion_link(
                    conn, request_id=request_id, task_id=task_id, discussion_id=discussion_id,
                )
            for role in result.get("returnedRoles") or ():
                if role in EXTENDED_SHARED_ROLE_NAMES:
                    usage_telemetry.record_event(
                        conn, strict=False, category="ops", action="worker_handback",
                        task_id=task_id, role=role, outcome="ok", source="protected_backend",
                        entity_id=f"{task_id}:{role}", dedup_key=f"draft_worker_handback:{task_id}:{role}",
                    )
            if accepted:
                usage_telemetry.record_event(conn, strict=False, category="ops", action="task_completed",
                                             task_id=task_id, outcome="ok", source="protected_backend",
                                             entity_id=task_id, dedup_key=f"snap_task_completed:{task_id}")
            stored_state = "completed" if accepted else "cancelled" if cancelled else "failed" if failed else state
            usage_telemetry.upsert_draft_link(conn, request_id=request_id, task_id=task_id, state=stored_state)
            updated = project_store.observe_cli_dispatch(conn, request_id, state, task_id)
            conn.commit()
        project = result.get("projectId")
        moved = linked and linked[1] != stored_state
        if updated or (moved and isinstance(project, str) and project_store._PROJECT_ID_RE.fullmatch(project)):
            project_id, event_task = updated or (project, task_id or request_id)
            _publish_event(project_id=project_id, task_id=event_task, sender_role="workbench",
                           kind="workbench_sync", text="")

    def _reconcile_pending_draft_links(*, force: bool = False) -> None:
        if db_state["path"] is None or not callable(draft_call) or not reconcile_lock.acquire(blocking=force):
            return
        try:
            with db_lock, closing(_open_wb_db()) as conn:
                pending_rows = usage_telemetry.list_pending_draft_links(conn, limit=10)
            loop_deadline = time.monotonic() + 2.0
            for req_id, _ in pending_rows:
                if time.monotonic() >= loop_deadline:
                    break
                with db_lock, closing(_open_wb_db()) as conn:
                    conn.execute("UPDATE telemetry_draft_links SET updated_at_ms=? WHERE request_id=?",
                                 (int(time.time() * 1000), req_id))
                    conn.commit()
                try:
                    result = draft_call("task_draft_status", request_id=req_id, include_project=True)
                    if isinstance(result, dict) and result.get("ok") is True and result.get("requestId") == req_id:
                        _observe_draft(result)
                    elif isinstance(result, dict) and result.get("code") == "task_draft_not_found":
                        with db_lock, closing(_open_wb_db()) as conn:
                            removed = conn.execute(
                                "UPDATE telemetry_draft_links SET state='not_found' "
                                "WHERE request_id=? AND state='submitting' AND created_at_ms<?",
                                (req_id, int(time.time() * 1000) - 60_000),
                            )
                            changed = project_store.observe_cli_dispatch(conn, req_id, "submission_unknown") if removed.rowcount else None
                            conn.commit()
                        if changed:
                            _publish_event(project_id=changed[0], task_id=changed[1], sender_role="workbench",
                                           kind="workbench_sync", text="")
                except (OSError, RuntimeError, ValueError, sqlite3.Error):
                    continue
        except (OSError, sqlite3.Error):
            return
        finally:
            reconcile_lock.release()

    def _sync_tracked_task_completion_from_snapshot(snapshot: dict[str, Any] | None) -> None:
        """Record completion/handback telemetry on read-only summary/report ONLY for already-tracked drafts."""
        if not isinstance(snapshot, dict) or db_state["path"] is None:
            return
        task_id_snap = str((snapshot.get("task") or {}).get("id") or "") if isinstance(snapshot.get("task"), dict) else ""
        if not task_id_snap or task_id_snap in ("no-task", "TASK-00000000"):
            return
        canon_tid = _canonical_task_ref(task_id_snap)
        try:
            with db_lock, closing(_open_wb_db()) as conn:
                usage_telemetry.ensure_schema(conn)
                tracked = conn.execute(
                    "SELECT 1 FROM telemetry_draft_links WHERE task_id = ? LIMIT 1",
                    (canon_tid,),
                ).fetchone()
                if not tracked:
                    tracked = conn.execute(
                        "SELECT 1 FROM telemetry_events WHERE source='protected_backend' "
                        "AND category='draft' AND action IN ('propose','committed') AND task_id = ? LIMIT 1",
                        (canon_tid,),
                    ).fetchone()
        except Exception:
            return
        if not tracked:
            return
        proj_id_snap = str(snapshot.get("projectId") or (snapshot.get("task") or {}).get("projectId") or project_store.DEFAULT_PROJECT_ID)
        sd = snapshot.get("stardust") if isinstance(snapshot.get("stardust"), dict) else {}
        agents_list = snapshot.get("agents") if isinstance(snapshot.get("agents"), list) else []
        worker_states = [
            str((a.get("activity") or {}).get("state") or "")
            for a in agents_list
            if isinstance(a, dict) and str(a.get("id") or "") not in ("", "codex")
        ]
        for item in _collect_snapshot_events(snapshot):
            if item.get("kind") == "worker_handback":
                _record_backend_telemetry(
                    category="ops",
                    action="worker_handback",
                    project_id=str(item.get("project_id") or proj_id_snap),
                    task_id=canon_tid,
                    role=str(item.get("sender_role") or ""),
                    outcome="ok",
                    source="protected_backend",
                    entity_id=f"{canon_tid}:{item.get('sender_role') or ''}",
                    dedup_key=f"coord_worker_handback:{item['event_id']}",
                )
        if sd.get("notification") == "completed" or (worker_states and all(st == "accepted" for st in worker_states)):
            _record_backend_telemetry(
                category="ops",
                action="task_completed",
                project_id=proj_id_snap,
                task_id=canon_tid,
                outcome="ok",
                source="protected_backend",
                entity_id=canon_tid,
                dedup_key=f"snap_task_completed:{canon_tid}",
            )

    approval_reply_lock = threading.Lock()
    approval_reply_state: dict[str, Any] = {
        "initialized": False,
        "in_flight": False,
        "seen": set(),
        "order": deque(),
        "tracked_admin": {},
        "last_poll": 0.0,
        "last_hint": None,
    }

    def _track_admin_request(request_id: Any, *, kind: str, title: str, project_id: str = "") -> None:
        if not isinstance(request_id, str) or not re.fullmatch(r"adminreq-[0-9a-f]{32}", request_id):
            return
        with approval_reply_lock:
            tracked = approval_reply_state["tracked_admin"]
            tracked[request_id] = {
                "kind": kind,
                "title": str(title or kind).strip()[:160],
                "project_id": project_id if project_store._PROJECT_ID_RE.fullmatch(project_id) else "",
            }
            while len(tracked) > 64:
                tracked.pop(next(iter(tracked)), None)

    def _collect_decided_approvals(snapshot: dict[str, Any] | None) -> tuple[list[dict[str, str]], bool]:
        rows: list[dict[str, str]] = []
        any_coord_ok = False
        if callable(draft_call):
            project_ids: list[str] = []
            snap_proj = ""
            if isinstance(snapshot, dict):
                snap_task = snapshot.get("task") if isinstance(snapshot.get("task"), dict) else {}
                snap_proj = str(snapshot.get("projectId") or snap_task.get("projectId") or "").strip()
            if project_store._PROJECT_ID_RE.fullmatch(snap_proj):
                project_ids.append(snap_proj)
            if shared or db_state["path"] is not None:
                try:
                    with db_lock, closing(_open_wb_db()) as conn:
                        for p in project_store.list_projects(conn):
                            pid = str(p.get("id") or "")
                            if not p.get("archived") and project_store._PROJECT_ID_RE.fullmatch(pid) and pid not in project_ids:
                                project_ids.append(pid)
                except (sqlite3.Error, OSError):
                    pass
            if project_store.DEFAULT_PROJECT_ID not in project_ids:
                project_ids.append(project_store.DEFAULT_PROJECT_ID)
            for pid in project_ids[:8]:
                try:
                    res = draft_call("approval_history_summary", limit=25, project_id=pid)
                    if isinstance(res, dict) and res.get("ok") is True and isinstance(res.get("items"), list):
                        any_coord_ok = True
                        for item in res["items"]:
                            if not isinstance(item, dict):
                                continue
                            outcome = str(item.get("outcome") or "").strip().lower()
                            if outcome not in ("approved", "used", "rejected", "expired", "stale"):
                                continue
                            req_id = str(item.get("request_id") or item.get("id") or "").strip()
                            kind = str(item.get("kind") or "approval").strip()
                            if not req_id:
                                continue
                            meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
                            raw_tid = str(item.get("task_id") or meta.get("task_id") or "").strip()
                            rows.append({
                                "kind": kind,
                                "request_id": req_id,
                                "outcome": outcome,
                                "outcome_label": str(item.get("outcome_label") or ("已批准" if outcome in ("approved", "used") else "已拒绝" if outcome == "rejected" else "已失效")).strip(),
                                "title": str(item.get("title") or item.get("kind_label") or req_id).strip()[:160],
                                "project_id": str(item.get("project_id") or pid).strip(),
                                "task_id": raw_tid,
                            })
                except Exception:
                    pass
            with approval_reply_lock:
                tracked_copy = list(approval_reply_state["tracked_admin"].items())
            resolved_admin_ids: list[str] = []
            for admin_req_id, info in tracked_copy:
                try:
                    res = draft_call("approval_history_summary", limit=1, project_id=info["project_id"] or project_store.DEFAULT_PROJECT_ID, task_ref=admin_req_id)
                    if isinstance(res, dict) and res.get("ok") is True and isinstance(res.get("items"), list):
                        any_coord_ok = True
                        if not res["items"]:
                            continue
                        item = res["items"][0]
                        outcome = str(item.get("outcome") or "").strip().lower()
                        if outcome in ("approved", "used", "rejected", "expired", "stale"):
                            resolved_admin_ids.append(admin_req_id)
                            rows.append({
                                "kind": info["kind"] or str(item.get("kind") or "policy"),
                                "request_id": admin_req_id,
                                "outcome": outcome,
                                "outcome_label": str(item.get("outcome_label") or ("已批准" if outcome in ("approved", "used") else "已拒绝" if outcome == "rejected" else "已失效")).strip(),
                                "title": info["title"] or str(item.get("title") or admin_req_id).strip()[:160],
                                "project_id": info["project_id"],
                                "task_id": "",
                            })
                except Exception:
                    continue
            if resolved_admin_ids:
                with approval_reply_lock:
                    for rid in resolved_admin_ids:
                        approval_reply_state["tracked_admin"].pop(rid, None)
        sw_store = switch_queue
        if sw_store is not None:
            for st_name, out_k, out_lbl in (("applied", "used", "已批准"), ("rejected", "rejected", "已拒绝")):
                try:
                    sw_rows = sw_store.list_items(status=st_name) or []
                except Exception:
                    sw_rows = []
                for req in sw_rows[-15:]:
                    if not isinstance(req, dict):
                        continue
                    req_id = str(req.get("requestId") or "").strip()
                    if not req_id:
                        continue
                    role = str(req.get("role") or "").strip()
                    prov = str(req.get("providerName") or req.get("providerId") or "").strip()
                    rows.append({
                        "kind": "provider_switch",
                        "request_id": req_id,
                        "outcome": out_k,
                        "outcome_label": out_lbl,
                        "title": f"切换 {role} 配置至「{prov}」" if role or prov else "配置切换",
                        "project_id": "",
                        "task_id": "",
                    })
        return rows, any_coord_ok

    def _sync_approval_decided_events(snapshot: dict[str, Any] | None) -> None:
        """Automatically push SSE reply notifications whenever any manual approval reaches a terminal decision."""
        if not callable(draft_call) and switch_queue is None:
            return
        now = time.monotonic()
        snap_task = snapshot.get("task") if isinstance(snapshot, dict) and isinstance(snapshot.get("task"), dict) else {}
        sd = snapshot.get("stardust") if isinstance(snapshot, dict) and isinstance(snapshot.get("stardust"), dict) else {}
        q_counts = sd.get("queueCounts") if isinstance(sd.get("queueCounts"), dict) else {}
        hint = (
            q_counts.get("pending"),
            snapshot.get("controlRole") if isinstance(snapshot, dict) else None,
            snapshot.get("approvalPolicy") if isinstance(snapshot, dict) else None,
            len(approval_reply_state["tracked_admin"]),
        )
        with approval_reply_lock:
            if approval_reply_state["in_flight"]:
                return
            initialized = approval_reply_state["initialized"]
            changed_hint = hint != approval_reply_state["last_hint"]
            if initialized and not changed_hint and (now - approval_reply_state["last_poll"]) < 2.0:
                return
            approval_reply_state["in_flight"] = True
            approval_reply_state["last_poll"] = now
            approval_reply_state["last_hint"] = hint
        try:
            decided, any_coord_ok = _collect_decided_approvals(snapshot)
        finally:
            with approval_reply_lock:
                approval_reply_state["in_flight"] = False
        new_items: list[dict[str, str]] = []
        with approval_reply_lock:
            seen = approval_reply_state["seen"]
            order = approval_reply_state["order"]
            if not approval_reply_state["initialized"]:
                if callable(draft_call) and not any_coord_ok:
                    return
                for row in decided:
                    dedup_out = "approved" if row["outcome"] in ("approved", "used") else row["outcome"]
                    key = f"{row['kind']}:{row['request_id']}:{dedup_out}"
                    if key not in seen:
                        seen.add(key)
                        order.append(key)
                approval_reply_state["initialized"] = True
                return
            for row in decided:
                dedup_out = "approved" if row["outcome"] in ("approved", "used") else row["outcome"]
                key = f"{row['kind']}:{row['request_id']}:{dedup_out}"
                if key in seen:
                    continue
                seen.add(key)
                order.append(key)
                while len(order) > 500:
                    old = order.popleft()
                    seen.discard(old)
                new_items.append(row)
        if not new_items:
            return
        snap_proj = str(
            (snapshot.get("projectId") if isinstance(snapshot, dict) else "")
            or snap_task.get("projectId")
            or project_store.DEFAULT_PROJECT_ID
        )
        if not project_store._PROJECT_ID_RE.match(snap_proj):
            snap_proj = project_store.DEFAULT_PROJECT_ID
        for row in new_items:
            proj = row["project_id"] if project_store._PROJECT_ID_RE.match(row["project_id"]) else snap_proj
            tid = row["task_id"] or "TASK-00000000"
            dedup_out = "approved" if row["outcome"] in ("approved", "used") else row["outcome"]
            reply_text = f"审批结果 · {row['outcome_label']}：{row['title']}"
            ev_id = f"approval:{row['kind']}:{row['request_id']}:{dedup_out}"
            try:
                _publish_event(
                    project_id=proj,
                    task_id=tid,
                    sender_role="workbench",
                    kind="approval_decided",
                    text=reply_text,
                    event_id=ev_id,
                    meta={
                        "approvalKind": row["kind"],
                        "requestId": row["request_id"],
                        "outcome": row["outcome"],
                        "outcomeLabel": row["outcome_label"],
                        "title": row["title"],
                    },
                )
                if row["kind"] in ("switch_lead", "policy", "provider_switch", "rebind_session"):
                    _publish_event(
                        project_id=proj,
                        task_id=tid,
                        sender_role="workbench",
                        kind="workbench_sync",
                        text="",
                        event_id=f"approval-sync:{row['kind']}:{row['request_id']}:{dedup_out}",
                    )
            except ValueError:
                pass

    def _save_terminal_snapshot(snapshot):
        if not production_blueprints or not isinstance(snapshot, dict):
            return
        task = snapshot.get("task") or {}
        ref = task.get("id")
        if not isinstance(ref, str) or not re.fullmatch(r"TASK-[A-F0-9]{8}", ref):
            return
        if (task.get("stage") or {}).get("label") not in _TERMINAL_PHASES:
            return
        with db_lock, closing(_open_wb_db()) as conn:
            project_id = _resolve_effective_task_project(
                conn, ref, task.get("projectId") or project_store.DEFAULT_PROJECT_ID,
            )
            record = project_store.history_snapshot(snapshot, ref, project_id)
            if not record or project_store.get_project(conn, project_id) is None:
                return
            row = conn.execute(
                "SELECT snapshot_json,deleted,origin_deployment FROM workbench_task_state WHERE task_id=?", (ref,),
            ).fetchone()
            if row and (row[0] or row[1] or row[2]):
                return
            with project_store._write_tx(conn):
                conn.execute(
                    "INSERT INTO workbench_task_state (task_id,project_id,title,updated_at,snapshot_json) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(task_id) DO UPDATE SET snapshot_json=excluded.snapshot_json "
                    "WHERE deleted=0 AND origin_deployment='' AND snapshot_json=''",
                    (ref, project_id, str(task.get("title") or ref)[:160], project_store._utc_now(), record),
                )
                conn.execute("INSERT OR IGNORE INTO task_projects VALUES (?,?,?)",
                             (ref, project_id, project_store._utc_now()))

    def _project_protected_snapshot_events(snapshot: dict[str, Any] | None) -> None:
        """Project verified member claim/handback/block events strictly from protected coordinator snapshots."""
        _reconcile_pending_draft_links()
        try:
            _save_terminal_snapshot(snapshot)
        except (OSError, ValueError, sqlite3.Error):
            pass
        try:
            _sync_approval_decided_events(snapshot)
        except Exception:
            pass
        for item in _collect_snapshot_events(snapshot):
            if item["event_id"] in baseline_coord_ids:
                continue
            try:
                _publish_event(**item)
            except ValueError:
                pass
            if _mark_seen_bounded("recorded_coord_ids", "recorded_coord_order", str(item["event_id"])):
                ev_kind = item.get("kind") or ""
                if ev_kind in ("worker_handback", "worker_blocked"):
                    meta_info = item.get("meta") if isinstance(item.get("meta"), dict) else {}
                    state_tok = str(meta_info.get("state") or "")
                    cat = "verify" if state_tok.startswith("verify_") else "ops"
                    t_ref = _canonical_task_ref(str(item.get("task_id") or ""))
                    r_ref = str(item.get("sender_role") or "")
                    dedup = f"coord_{ev_kind}:{item['event_id']}" if ev_kind == "worker_handback" else ""
                    _record_backend_telemetry(
                        category=cat,
                        action=ev_kind,
                        project_id=str(item.get("project_id") or project_store.DEFAULT_PROJECT_ID),
                        task_id=t_ref,
                        role=r_ref,
                        outcome="ok" if ev_kind == "worker_handback" else "blocked",
                        reason_code=state_tok,
                        source="protected_backend",
                        entity_id=f"{t_ref}:{r_ref}" if (t_ref or r_ref) else str(item["event_id"]),
                        dedup_key=dedup,
                    )
        if isinstance(snapshot, dict) and db_state["path"] is not None:
            task_id_snap = str((snapshot.get("task") or {}).get("id") or "") if isinstance(snapshot.get("task"), dict) else ""
            proj_id_snap = str(snapshot.get("projectId") or (snapshot.get("task") or {}).get("projectId") or project_store.DEFAULT_PROJECT_ID)
            sd = snapshot.get("stardust") if isinstance(snapshot.get("stardust"), dict) else {}
            task_q = snapshot.get("taskQueue") if isinstance(snapshot.get("taskQueue"), dict) else {}
            q_counts = sd.get("queueCounts") if isinstance(sd.get("queueCounts"), dict) else {}
            raw_pending = task_q.get("pendingCount") if "pendingCount" in task_q else q_counts.get("pending")
            pending_cnt = int(raw_pending or 0) if not isinstance(raw_pending, bool) else 0
            sessions_map = sd.get("sessions") if isinstance(sd.get("sessions"), dict) else {}
            agents_list = snapshot.get("agents") if isinstance(snapshot.get("agents"), list) else []
            worker_states = [
                str((a.get("activity") or {}).get("state") or "")
                for a in agents_list
                if isinstance(a, dict) and str(a.get("id") or "") not in ("", "codex")
            ]
            if task_id_snap and task_id_snap not in ("no-task", "TASK-00000000"):
                canon_tid = _canonical_task_ref(task_id_snap)
                _record_backend_telemetry(
                    category="draft",
                    action="committed",
                    project_id=proj_id_snap,
                    task_id=canon_tid,
                    outcome="ok",
                    source="protected_backend",
                    entity_id=canon_tid,
                    dedup_key=f"task_committed:{canon_tid}",
                )
                if sd.get("notification") == "completed" or (
                    worker_states and all(st == "accepted" for st in worker_states)
                ):
                    _record_backend_telemetry(
                        category="ops",
                        action="task_completed",
                        project_id=proj_id_snap,
                        task_id=canon_tid,
                        outcome="ok",
                        source="protected_backend",
                        entity_id=canon_tid,
                        dedup_key=f"snap_task_completed:{canon_tid}",
                    )
            attempt_by_role = {
                str(a.get("id") or ""): str((a.get("assignment") or {}).get("currentAttemptId") or "a1")
                for a in agents_list
                if isinstance(a, dict) and str(a.get("id") or "")
            }
            verify_transitions: list[tuple[str, str, int, str]] = []
            for r_id, s_val in sessions_map.items():
                if not isinstance(s_val, dict):
                    continue
                hk = str(s_val.get("hooks") or "").strip()
                if hk not in ("passed", "failed"):
                    continue
                t_key = f"{task_id_snap}:{r_id}"
                init_epoch: int | None = None
                init_last_hk: str | None = None
                with telemetry_lock:
                    known = t_key in telemetry_state["verify_hook_states"]
                if not known and (shared or db_state["path"] is not None):
                    try:
                        with db_lock, closing(_open_wb_db()) as conn:
                            prior_rows = conn.execute(
                                "SELECT outcome FROM telemetry_events "
                                "WHERE category='verify' AND action='worker_handback' "
                                "AND source='protected_backend' AND task_id=? AND role=? "
                                "ORDER BY id DESC",
                                (task_id_snap, str(r_id)),
                            ).fetchall()
                        init_epoch = len(prior_rows)
                        if prior_rows:
                            init_last_hk = "passed" if prior_rows[0][0] == "ok" else "failed"
                    except Exception:
                        init_epoch = 0
                with telemetry_lock:
                    hook_states = telemetry_state["verify_hook_states"]
                    hook_epochs = telemetry_state["verify_hook_epochs"]
                    if t_key not in hook_states:
                        hook_epochs[t_key] = init_epoch or 0
                        if init_last_hk is not None:
                            hook_states[t_key] = init_last_hk
                    if hook_states.get(t_key) != hk:
                        if len(hook_states) >= 1024 and t_key not in hook_states:
                            evict_k = next(iter(hook_states))
                            hook_states.pop(evict_k, None)
                            hook_epochs.pop(evict_k, None)
                        next_ep = int(hook_epochs.get(t_key, 0)) + 1
                        hook_states[t_key] = hk
                        hook_epochs[t_key] = next_ep
                        att_tok = attempt_by_role.get(str(r_id), "a1") or "a1"
                        verify_transitions.append((str(r_id), hk, next_ep, att_tok))
            for r_id, hk, ep, att_tok in verify_transitions:
                _record_backend_telemetry(
                    category="verify",
                    action="worker_handback",
                    project_id=proj_id_snap,
                    task_id=task_id_snap,
                    role=r_id,
                    outcome="ok" if hk == "passed" else "blocked",
                    reason_code="" if hk == "passed" else "verify_hook_failed",
                    source="protected_backend",
                    entity_id=f"{task_id_snap}:{r_id}" if task_id_snap else r_id,
                    dedup_key=f"snap_verify:{task_id_snap}:{r_id}:{att_tok}:v{ep}:{hk}" if task_id_snap else "",
                )
            sig_parts = [
                task_id_snap,
                str(pending_cnt),
                json.dumps(
                    {str(k): str((v or {}).get("hooks") or "") for k, v in sessions_map.items() if isinstance(v, dict)},
                    sort_keys=True,
                ),
                json.dumps({
                    str(a.get("id") or ""): str((a.get("activity") or {}).get("state") or "")
                    for a in (snapshot.get("agents") or []) if isinstance(a, dict)
                }, sort_keys=True),
            ]
            snap_sig = "|".join(sig_parts)
            should_record_snap = False
            with telemetry_lock:
                if snap_sig != telemetry_state["last_snap_sig"]:
                    telemetry_state["last_snap_sig"] = snap_sig
                    should_record_snap = True
            if should_record_snap:
                try:
                    with db_lock, closing(_open_wb_db()) as conn:
                        usage_telemetry.record_snapshot(conn, snapshot)
                        conn.commit()
                except Exception:
                    pass

    def read_selected_snapshot(ref):
        try:
            reply = draft_call("board_snapshot", deployment_id=deployment_id, task_ref=ref)
        except (OSError, RuntimeError, ValueError):
            return None, "snapshot_unavailable"
        if not isinstance(reply, dict) or reply.get("ok") is not True:
            missing = isinstance(reply, dict) and reply.get("code") == "board_task_not_found"
            return None, "unknown_task" if missing else "snapshot_unavailable"
        value = reply.get("snapshot")
        if (reply.get("deploymentId") != deployment_id or not isinstance(value, dict)
                or (value.get("task") or {}).get("id") != ref):
            return None, "snapshot_unavailable"
        return value, ""

    seen_active_refs = set()
    closing_refs = {}

    def project_active_snapshots(snapshot):
        _project_protected_snapshot_events(snapshot)
        if not production_blueprints or not isinstance(snapshot, dict):
            return
        primary = (snapshot.get("task") or {}).get("id")
        refs = [item["taskRef"] for item in snapshot.get("activeTasks", [])
                if isinstance(item, dict) and re.fullmatch(r"TASK-[0-9A-F]{8}", str(item.get("taskRef", "")))]
        active = set(refs)
        for ref in seen_active_refs - active:
            closing_refs[ref] = 3
        seen_active_refs.clear()
        seen_active_refs.update(active)
        closing_refs.pop(primary, None)
        for ref in dict.fromkeys((*refs[:4], *closing_refs)):
            if ref == primary:
                continue
            selected, _ = read_selected_snapshot(ref)
            if selected is not None:
                _project_protected_snapshot_events(selected)
            if ref in closing_refs:
                phase = (((selected or {}).get("task") or {}).get("stage") or {}).get("label")
                if phase in _TERMINAL_PHASES or closing_refs[ref] <= 1:
                    closing_refs.pop(ref)
                else:
                    closing_refs[ref] -= 1

    if isinstance(state, SharedWindowState):
        state._on_snapshot = project_active_snapshots

    class Handler(BaseHTTPRequestHandler):
        def _open_db(self) -> sqlite3.Connection:
            return _open_wb_db()

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if shared:
                self.send_header("Content-Security-Policy", WORKBENCH_CSP if draft_call is not None else SHARED_CSP)
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _snapshot(self) -> tuple[dict[str, Any] | None, bool, str]:
            if demo:
                return _demo_snapshot(), True, time.strftime("%H:%M:%S")
            snapshot, offline, last_ok = state.snapshot() if state else (None, True, "")
            return snapshot, not offline, last_ok

        def _draft_json(self, status, body):
            if self._cli_request and self.command == "POST" and status < 300 and body.get("ok") is True:
                path = self.path.partition("?")[0]
                if (path in (PROJECTS_PATH, MODELS_DEFAULT_PATH, HOST_MODES_PATH, QUOTA_POOLS_REFRESH_PATH,
                             POLICY_REQUEST_PATH, LEAD_CONTROLLER_REQUEST_PATH)
                        or TASK_MANAGE_RE.fullmatch(path) or TASK_MESSAGES_RE.fullmatch(path)):
                    self._publish_cli_sync()
            self._send(status, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _publish_cli_sync(self, project_id=project_store.DEFAULT_PROJECT_ID, task_id="TASK-00000000"):
            _publish_event(project_id=project_id, task_id=task_id, sender_role="workbench",
                           kind="workbench_sync", text="")

        def _draft_error(self, status, code):
            self._draft_json(status, {"ok": False, "code": code})

        def _reject_post(self, status, code):
            self._draft_error(status, code)
            # Let the browser receive the error even when Windows would otherwise
            # reset a connection closed with unread request bytes.
            try:
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.settimeout(0.10)
                self.rfile.read1(MAX_TASK_DRAFT_BYTES)
            except OSError:
                pass

        def _local_host(self):
            return (self.client_address[0] == "127.0.0.1"
                    and self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"])

        def _draft_origin(self, *, browser_read=False):
            if not self._local_host():
                return False
            expected = f"http://127.0.0.1:{self.server.server_port}"
            origins = self.headers.get_all("Origin")
            site = self.headers.get_all("Sec-Fetch-Site")
            if site is not None and site != ["same-origin"]:
                return False
            if origins is not None:
                return origins == [expected]
            return browser_read and site == ["same-origin"]

        def _workbench_origin(self, *, browser_read=False):
            return self._cli_request or self._draft_origin(browser_read=browser_read)

        _cli_request = False
        _cli_token = cli_token
        _cli_proof_seen = False

        def _check_cli_header(self, path):
            self._cli_request = False
            values = self.headers.get_all("X-TeamUp-CLI-Token")
            if values is None and path not in (CLI_TASKS_PATH, CLI_DISPATCH_PATH, CLI_EXPORT_PATH, CLI_PROFILE_IMPORT_PATH):
                return True
            read = self.command == "GET" and (
                path in (OPS_STATUS_PATH, QUOTA_POOLS_PATH, DRAFT_PENDING_PATH, PROJECTS_PATH, PROJECT_MOUNTS_PATH,
                         MODELS_PATH, HOST_MODES_PATH, DIFF_PATH, APPROVALS_HISTORY_PATH, CLI_TASKS_PATH, CLI_EXPORT_PATH)
                or (path == EVENTS_PATH and self._cli_proof_seen)
                or TASK_MESSAGES_RE.fullmatch(path) or TASK_CONCLUSIONS_RE.fullmatch(path)
            )
            write = self.command == "POST" and (
                path in (PROJECTS_PATH, PROJECT_MOUNTS_PATH, MODELS_DEFAULT_PATH, HOST_MODES_PATH, QUOTA_POOLS_REFRESH_PATH,
                         CLI_DISPATCH_PATH, CLI_PROFILE_IMPORT_PATH, POLICY_REQUEST_PATH, LEAD_CONTROLLER_REQUEST_PATH)
                or TASK_MESSAGES_RE.fullmatch(path) or TASK_MANAGE_RE.fullmatch(path)
            )
            self._cli_request = bool(
                self._cli_token and (read or write) and self._local_host()
                and self.headers.get_all("Origin") is None
                and self.headers.get_all("Sec-Fetch-Site") is None
                and values is not None and len(values) == 1
                and re.fullmatch(r"[0-9a-f]{64}", values[0])
                and hmac.compare_digest(values[0], self._cli_token)
            )
            if not self._cli_request:
                if self.command == "POST":
                    self._reject_post(403, "cli_access_denied")
                else:
                    self._draft_error(403, "cli_access_denied")
            else:
                self.close_connection = True
            return self._cli_request

        def _cli_proof(self, query):
            challenge = re.fullmatch(r"challenge=([0-9a-f]{64})", query)
            if (not self._cli_token or challenge is None or not self._local_host()
                    or self.headers.get_all("Origin") is not None
                    or self.headers.get_all("Sec-Fetch-Site") is not None
                    or self.headers.get_all("X-TeamUp-CLI-Token") is not None
                    or self.request_version != "HTTP/1.1"):
                self._draft_error(403, "cli_access_denied")
                return
            proof = hmac.new(self._cli_token.encode("ascii"),
                             ("teamup.cli_session.v1:" + challenge[1]).encode("ascii"),
                             hashlib.sha256).hexdigest()
            self.protocol_version = "HTTP/1.1"
            self.close_connection = False
            self._cli_proof_seen = True
            self.connection.settimeout(5)
            self._draft_json(200, {"ok": True, "proof": proof})

        def _draft_result(self, result, *, submit=False):
            if not isinstance(result, dict):
                self._draft_error(503, "draft_unavailable")
                return
            if result.get("ok") is not True:
                code = result.get("code")
                if isinstance(code, str) and code in DRAFT_ERRORS:
                    self._draft_json(DRAFT_ERRORS[code], {"ok": False, "code": code, **_dispatch_details(result)})
                else:
                    self._draft_error(503, "draft_unavailable")
                return
            request_id, state = result.get("requestId"), result.get("state")
            if (not isinstance(request_id, str) or not DRAFT_ID.fullmatch(request_id)
                    or not isinstance(state, str) or state not in DRAFT_STATES):
                self._draft_error(503, "draft_unavailable")
                return
            body = {"ok": True, "requestId": request_id, "state": state}
            if state == "queued":
                position = result.get("position")
                if type(position) is not int or not 1 <= position <= 10000:
                    self._draft_error(503, "draft_unavailable")
                    return
                body["position"] = position
            if state == "committed":
                task_id = result.get("taskId")
                if not isinstance(task_id, str) or not re.fullmatch(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", task_id):
                    self._draft_error(503, "draft_unavailable")
                    return
                body["taskId"] = task_id
                body["taskRef"] = _canonical_task_ref(task_id)
                if result.get("taskAccepted") is True:
                    body["taskAccepted"] = True
                elif result.get("taskCancelled") is True:
                    body["taskCancelled"] = True
                elif result.get("taskFailure") in _TASK_FAILURE_CODES:
                    body["taskFailure"] = result["taskFailure"]
            if shared or db_state["path"] is not None:
                try:
                    _observe_draft(result, submit=submit)
                except (OSError, sqlite3.Error):
                    pass  # The durable submission intent remains eligible for reconciliation.
            self._draft_json(202 if submit and state in ("pending", "queued") else 200, body)

        def _draft_status(self, query):
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "draft_origin_denied")
                return
            field, _, request_id = query.partition("=")
            if field != "request_id" or not DRAFT_ID.fullmatch(request_id):
                self._draft_error(400, "bad_task_draft")
                return
            try:
                result = draft_call("task_draft_status", request_id=request_id)
            except (OSError, ValueError, RuntimeError):
                self._draft_error(503, "draft_unavailable")
                return
            self._draft_result(result)

        def _read_json_post(self, max_bytes: int = MAX_WORKBENCH_POST_BYTES) -> dict[str, Any] | None:
            if not self._workbench_origin():
                self._reject_post(403, "draft_origin_denied")
                return None
            types = self.headers.get_all("Content-Type", [])
            if len(types) != 1 or self.headers.get_content_type() != "application/json":
                self._reject_post(415, "draft_json_required")
                return None
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get_all("Transfer-Encoding") is not None
                    or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,6}", lengths[0])):
                self._reject_post(400, "bad_request")
                return None
            size = int(lengths[0])
            if size > max_bytes:
                self._reject_post(413, "payload_too_large")
                return None
            self.connection.settimeout(SHARED_PIPE_TIMEOUT_SECONDS)
            try:
                raw = self.rfile.read(size)
            except OSError:
                self._draft_error(400, "bad_request")
                return None
            if len(raw) != size:
                self._draft_error(400, "bad_request")
                return None

            def unique_fields(pairs):
                fields = {}
                for key, value in pairs:
                    if key in fields:
                        raise ValueError("duplicate_json_key")
                    fields[key] = value
                return fields

            try:
                parsed = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_fields)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
                self._draft_error(400, "bad_request")
                return None
            if not isinstance(parsed, dict):
                self._draft_error(400, "bad_request")
                return None
            return parsed

        def _parse_query(self, query: str, *, max_fields: int = 8) -> dict[str, str]:
            if len(query) > 512:
                raise ValueError("query_too_long")
            if not query:
                return {}
            pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=False, max_num_fields=max_fields)
            out: dict[str, str] = {}
            for key, value in pairs:
                if key in out:
                    raise ValueError("duplicate_query_param")
                out[key] = value
            return out

        def _projects_get(self, query: str) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            try:
                params = self._parse_query(query, max_fields=2)
                if not set(params) <= {"include_archived"}:
                    raise ValueError("unexpected_query_param")
                raw_inc = params.get("include_archived", "0").strip().lower()
                if raw_inc in ("0", "false", ""):
                    include_archived = False
                elif raw_inc in ("1", "true"):
                    include_archived = True
                else:
                    raise ValueError("invalid_include_archived")
            except ValueError as exc:
                self._draft_error(400, str(exc) or "bad_request")
                return
            with db_lock, closing(self._open_db()) as conn:
                projects = project_store.list_projects(conn, include_archived=include_archived)
                task_states = project_store.list_workbench_task_states(conn)
                terminal_states = {(request_id, task_id): end for request_id, task_id, end in conn.execute(
                    "SELECT request_id, task_id, state FROM telemetry_draft_links "
                    "WHERE state IN ('completed','cancelled','failed') AND task_id != ''"
                )}
            for task_id, task in task_states.items():
                end = terminal_states.get((task.get("request_id"), task_id))
                if end:
                    task["terminal_state"] = "accepted" if end == "completed" else end
            self._draft_json(200, {"ok": True, "projects": projects, "taskStates": task_states})

        def _cli_task_lookup(self, conn, ref):
            snap, online, _ = self._snapshot()
            live = snap.get("task") or {} if online and isinstance(snap, dict) else {}
            live_ref = _canonical_task_ref(str(live.get("id") or ""))
            live_ref = live_ref if re.fullmatch(r"TASK-[0-9A-F]{8}", live_ref) and live_ref != "TASK-00000000" else ""
            active = {item["taskRef"]: item for item in (snap or {}).get("activeTasks", [])} if online else {}
            if not ref:
                ref = next(iter(active)) if len(active) == 1 else live_ref
            if not ref:
                return None
            candidates = _task_id_candidates(ref)
            records = project_store.list_workbench_task_states(conn)
            state_rec = next((records[key] for key in candidates if key in records), None)
            if state_rec is None and DRAFT_ID.fullmatch(ref):
                state_rec = next((row for row in records.values() if row.get("request_id") == ref), None)
            if state_rec and state_rec["deleted"]:
                return None
            canon = _canonical_task_ref(state_rec["task_id"] if state_rec else candidates[0])
            entry = active.get(canon)
            is_live = canon == live_ref
            if not state_rec and not is_live and not entry:
                return None
            if not is_live and entry:
                selected, _ = self._selected_task_snapshot(canon)
                if selected:
                    snap, live, is_live = selected, selected["task"], True
            project = ((state_rec or {}).get("project_id") or (entry or {}).get("projectId")
                       or (live.get("projectId") if is_live else None) or (snap or {}).get("projectId"))
            return {
                "taskRef": canon, "projectId": project or project_store.DEFAULT_PROJECT_ID,
                "title": ((state_rec or {}).get("display_title") or (state_rec or {}).get("title")
                          or (entry or {}).get("title") or (live.get("title") if is_live else None) or canon),
                "archived": bool((state_rec or {}).get("archived")),
                "startRequestId": (state_rec or {}).get("request_id", ""),
                "startState": (state_rec or {}).get("start_state", ""),
                **({"originDeployment": state_rec["origin_deployment"]}
                   if state_rec and state_rec.get("origin_deployment") else {}),
                "status": (state_rec or {}).get("start_state") or "local_session",
                "phase": None, "branches": [], "collectReady": False,
                **(self._cli_runtime_fields(snap) if is_live else {}),
                **({"active": True, "counts": entry["counts"]} if entry else {}),
                **({"phase": entry["stageLabel"], "collectReady": entry["collectReady"]}
                   if entry and not is_live else {}),
            }

        @staticmethod
        def _cli_runtime_fields(snap):
            current = snap["task"]
            pool = current.get("dispatchPool")
            branches = [{"role": a.get("id"), "state": (a.get("activity") or {}).get("state"),
                              **_branch_diagnostic(a.get("activity") or {}),
                              **({"writeRequired": a["writeRequired"]} if type(a.get("writeRequired")) is bool else {}),
                              "handedBack": a.get("handedBack") is True,
                              "receipts": [r["publicRef"] for r in a.get("receipts") or []
                                           if isinstance(r, dict) and re.fullmatch(r"RCP-[0-9A-F]{8}", str(r.get("publicRef") or ""))]}
                             for a in (snap.get("agents") or []) if isinstance(a, dict)]
            if pool and pool.get("mode") == "dynamic_pool":
                if not isinstance(pool.get("counts"), dict) and isinstance(pool.get("cards"), list):
                    cards_list = pool["cards"]
                    pool = {
                        **pool,
                        "counts": {
                            "total": len(cards_list),
                            "claimed": sum(1 for c in cards_list if c.get("assignedRole")),
                            "unclaimed": sum(1 for c in cards_list if not c.get("assignedRole")),
                            "green": sum(1 for c in cards_list if c.get("status") in ("passed", "rescued_passed")),
                            "red": sum(1 for c in cards_list if c.get("status") in ("failed_exhausted", "rescue_failed", "blocked_non_retryable")),
                            "running": sum(1 for c in cards_list if c.get("status") in ("executing", "rescuing")),
                            "rework": sum(1 for c in cards_list if c.get("status") == "queued" and (c.get("attempt") or 0) > 0),
                        },
                    }
                by_role = {item["role"]: item for item in (pool.get("byRole") or [])}
                lead = current.get("leadRole") or (snap.get("pilot") or {}).get("controlRole") or "codex"
                for branch in branches:
                    branch["writeRequired"] = False
                    role = branch["role"]
                    totals = by_role.get(role)
                    if not totals:
                        continue
                    if totals["running"]:
                        branch.update(state="executing")
                        if role != lead:
                            branch["handedBack"] = False
                    elif role == lead:
                        continue
                    elif totals["red"]:
                        red_cards = [card for card in pool["cards"] if card["assignedRole"] == role
                                     and card["status"] in ("failed_exhausted", "rescue_failed", "blocked_non_retryable")]
                        latest = max(red_cards, key=lambda card: card["endedAt"] or 0, default={})
                        branch.update(state="needs-verification", handedBack=bool(totals["green"]),
                                      **_branch_diagnostic(latest))
                    elif totals["green"]:
                        branch.update(state="returned", handedBack=True)
            return {
                "phase": (current.get("stage") or {}).get("label"),
                "status": current.get("status") or current.get("lifecycle"),
                "branches": branches,
                **({"finalApproval": current["finalApproval"]} if isinstance(current.get("finalApproval"), dict) else {}),
                "collectReady": _task_collect_ready(current, snap.get("agents")),
                **({
                    "dispatchPool": pool,
                    "cards": [{**card, "state": card["status"], "handedBack": card["status"] in ("passed", "rescued_passed"),
                               "rescuedByLead": card["rescueAttempted"]} for card in pool["cards"]],
                    "passedCount": pool["counts"]["green"], "failedCount": pool["counts"]["red"],
                    "totalCards": pool["counts"]["total"], "poolTerminal": pool["terminal"],
                    "poolAllowsPartial": pool["allowPartialAcceptance"],
                    "partialSuccess": bool(pool["terminal"] and pool["counts"]["green"] and pool["counts"]["red"]),
                } if pool and pool.get("mode") == "dynamic_pool" else {}),
            }

        def _selected_task_snapshot(self, ref):
            return read_selected_snapshot(ref)

        def _stored_history_snapshot(self, ref):
            with db_lock, closing(self._open_db()) as conn:
                saved = project_store.saved_history(conn, ref)
            if saved and not saved[3]:
                wire = project_store.history_snapshot(saved[2], ref, saved[1])
                if wire:
                    return {"historical": True, "originDeployment": saved[0], "snapshot": json.loads(wire)}
            return None

        def _cli_history_fields(self, task, ref):
            if (production_blueprints and re.fullmatch(r"TASK-[0-9A-F]{8}", ref)
                    and task.get("phase") is None):
                snap, error = self._selected_task_snapshot(ref)
                if snap:
                    return self._cli_runtime_fields(snap)
                if error == "unknown_task" and task.get("originDeployment"):
                    replay = self._stored_history_snapshot(ref)
                    if replay:
                        fields = self._cli_runtime_fields(replay["snapshot"])
                        return {key: fields[key] for key in ("phase", "branches")}
            return {}

        def _cli_task_wait_get(self, params):
            ref = params.get("task", "")
            by_request = bool(DRAFT_ID.fullmatch(ref))
            if (set(params) != {"wait", "task"} or params["wait"] != "1"
                    or not (by_request or re.fullmatch(r"TASK-[0-9A-F]{8}", ref))):
                raise ValueError("bad_task_query")
            cursor = bus.replay_info(limit=1)["latest_seq"]
            if by_request:
                ref = ref.lower()
            with db_lock, closing(self._open_db()) as conn:
                task = self._cli_task_lookup(conn, ref)
                if task and task.get("originDeployment"):
                    self._draft_error(409, "historical_task_readonly")
                    return
                request_id = ref if by_request else (task or {}).get("startRequestId")
                if not request_id:
                    links = conn.execute("SELECT request_id FROM telemetry_draft_links WHERE task_id=? LIMIT 2",
                                         (ref,)).fetchall()
                    if len(links) == 1:
                        request_id = links[0][0]
            if not request_id:
                if not task or task["phase"] is None:
                    self._draft_error(404, "unknown_task")
                    return
                terminal = _TERMINAL_PHASES.get(task["phase"])
                self._draft_json(200, {"ok": True, "eventCursor": cursor,
                                      "task": {**task, "startState": "committed", "terminalState": terminal}})
                return
            if not isinstance(request_id, str) or not DRAFT_ID.fullmatch(request_id):
                self._draft_error(503, "draft_unavailable")
                return
            try:
                result = draft_call("task_draft_status", request_id=request_id, include_project=True)
            except (OSError, ValueError, RuntimeError):
                self._draft_error(503, "draft_unavailable")
                return
            if not isinstance(result, dict) or result.get("ok") is not True:
                missing = isinstance(result, dict) and result.get("code") == "task_draft_not_found"
                self._draft_error(404 if missing else 503, "unknown_task" if missing else "draft_unavailable")
                return
            start = result.get("state")
            native = result.get("taskId")
            project = result.get("projectId") or (task or {}).get("projectId") or project_store.DEFAULT_PROJECT_ID
            if (result.get("requestId") != request_id or not isinstance(start, str) or start not in DRAFT_STATES
                    or not isinstance(project, str) or not project_store._PROJECT_ID_RE.fullmatch(project)
                    or (start == "committed" and (not isinstance(native, str)
                        or not re.fullmatch(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", native)))
                    or (start != "committed" and (native or not by_request))
                    or (not by_request and _canonical_task_ref(native) != ref)
                    or (result.get("taskAccepted") is True and result.get("taskCancelled") is True)):
                self._draft_error(503, "draft_unavailable")
                return
            task_ref = _canonical_task_ref(native) if start == "committed" else request_id
            _observe_draft(result)
            if task_ref != (task or {}).get("taskRef"):
                with db_lock, closing(self._open_db()) as conn:
                    task = self._cli_task_lookup(conn, task_ref)
            task = task or {"phase": None, "collectReady": False, "branches": []}
            if start == "committed":
                task.update(self._cli_history_fields(task, task_ref))
            failure = result.get("taskFailure")
            if failure not in _TASK_FAILURE_CODES:
                failure = None
            terminal = ("accepted" if result.get("taskAccepted") is True else
                        "cancelled" if result.get("taskCancelled") is True or start == "cancelled" else
                        "failed" if failure else
                        _TERMINAL_PHASES.get(task.get("phase")))
            phase = {"accepted": "已验收", "cancelled": "已取消", "failed": "工单已结束 · 未验收"}.get(terminal) or task.get("phase")
            self._draft_json(200, {
                "ok": True, "eventCursor": cursor,
                "task": {**task, "taskRef": task_ref, "projectId": project, "startRequestId": request_id,
                         "startState": start, "terminalState": terminal, "phase": phase,
                         **({"failureCode": failure} if failure else {})},
            })

        def _cli_tasks_get(self, query):
            try:
                params = self._parse_query(query, max_fields=3)
                if "wait" in params:
                    self._cli_task_wait_get(params)
                    return
                if "retry_failed" in params:
                    _reconcile_pending_draft_links(force=True)
                    self._cli_retry_failed_get(params)
                    return
                if not set(params) <= {"list", "archived", "project_id", "task"}:
                    raise ValueError("bad_task_query")
                _reconcile_pending_draft_links()
                snapshot, online, _ = self._snapshot()
                active = {item["taskRef"]: item for item in (snapshot or {}).get("activeTasks", [])} if online else {}
                if not params and len(active) > 1:
                    self._draft_json(200, {"ok": True, "activeTasks": list(active.values())})
                    return
                with db_lock, closing(self._open_db()) as conn:
                    if params.get("list") == "1":
                        project = params.get("project_id")
                        if project is not None and not project_store._PROJECT_ID_RE.fullmatch(project):
                            raise ValueError("invalid_project_id")
                        archived = params.get("archived") == "1"
                        records = project_store.list_workbench_task_states(conn)
                        tasks = [{
                            "taskRef": key, "projectId": row["project_id"],
                            "title": row.get("display_title") or row["title"],
                            "startRequestId": row.get("request_id", ""), "startState": row.get("start_state", ""),
                            "archived": row["archived"],
                            **({"originDeployment": row["origin_deployment"]} if row.get("origin_deployment") else {}),
                        } for key, row in records.items()
                            if not row["deleted"] and row["archived"] == archived and (not project or row["project_id"] == project)]
                        live = self._cli_task_lookup(conn, "")
                        if (live and live["archived"] == archived and (not project or live["projectId"] == project)
                                and all(row["taskRef"] != live["taskRef"] for row in tasks)):
                            tasks.insert(0, live)
                        present = {row["taskRef"] for row in tasks}
                        for item in active.values():
                            if not archived and item["taskRef"] not in present and (not project or item["projectId"] == project):
                                tasks.append({**item, "archived": False})
                        for row in tasks:
                            item = active.get(row["taskRef"])
                            if item:
                                row.update(active=True, phase=item["stageLabel"], collectReady=item["collectReady"],
                                           counts=item["counts"])
                        self._draft_json(200, {"ok": True, "tasks": tasks})
                        return
                    ref = project_store._validate_task_id(params["task"]) if "task" in params else ""
                    task = self._cli_task_lookup(conn, ref)
                    if task is None:
                        self._draft_error(404, "unknown_task")
                        return
                    notes = project_store.list_messages(conn, task["projectId"], task_id=task["taskRef"])
            except (ValueError, sqlite3.Error):
                self._draft_error(400, "bad_task_query")
                return
            task.update(self._cli_history_fields(task, task["taskRef"]))
            self._draft_json(200, {"ok": True, "task": task, "messages": notes})

        def _cli_retry_failed_get(self, params):
            ref = params.get("task")
            if (set(params) != {"task", "retry_failed"} or params["retry_failed"] != "1"
                    or not re.fullmatch(r"TASK-[0-9A-F]{8}", str(ref or ""))):
                self._draft_error(400, "bad_task_query")
                return
            with db_lock, closing(self._open_db()) as conn:
                row = conn.execute(
                    "SELECT request_id,project_id FROM workbench_task_state WHERE task_id=? "
                    "AND deleted=0 AND start_state='committed'", (ref,),
                ).fetchone()
            if not row or not DRAFT_ID.fullmatch(row[0]):
                self._draft_error(404, "retry_task_not_found")
                return
            try:
                result = draft_call("task_draft_status", request_id=row[0], include_project=True, include_retry=True)
            except (OSError, RuntimeError, ValueError):
                self._draft_error(503, "retry_spec_unavailable")
                return
            if (not isinstance(result, dict) or not result.get("ok") or result.get("state") != "committed"
                    or result.get("requestId") != row[0] or result.get("projectId") != row[1]
                    or _canonical_task_ref(result.get("taskId", "")) != ref):
                self._draft_error(409, "retry_spec_unavailable")
                return
            retry = result.get("retry")
            if not isinstance(retry, dict) or retry.get("code") == "retry_no_failed_cards":
                self._draft_error(409, "retry_no_failed_cards" if retry else "retry_requires_terminal_pool")
                return
            if set(retry) != {"leadRole", "spec"} or retry["leadRole"] not in lead_router.CONTROLLERS:
                self._draft_error(503, "retry_spec_unavailable")
                return
            self._draft_json(200, {"ok": True, "taskRef": ref, "projectId": row[1],
                                   "leadRole": retry["leadRole"], "spec": retry["spec"]})

        def _cli_export_get(self, query):
            from trisession.dispatch_spec import CARD_ID

            try:
                params = self._parse_query(query, max_fields=2)
                if (not {"task"} <= params.keys() <= {"task", "role", "card"}
                        or not re.fullmatch(r"TASK-[0-9A-F]{8}|T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", params["task"])
                        or ("role" in params and params["role"] not in EXTENDED_SHARED_ROLE_NAMES)
                        or ("card" in params and not CARD_ID.fullmatch(params["card"]))):
                    raise ValueError("invalid_export_query")
                args = {"task_id": params["task"]}
                args.update({name: params[name] for name in ("role", "card") if name in params})
                result = draft_call("export_project_bundle", **args)
            except ValueError:
                self._draft_error(400, "invalid_export_query")
                return
            except (OSError, RuntimeError):
                self._draft_error(503, "project_export_unavailable")
                return
            if not isinstance(result, Mapping) or result.get("ok") is not True:
                code = result.get("code") if isinstance(result, Mapping) else None
                if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,80}", code):
                    code = "project_export_unavailable"
                self._draft_error(409 if code != "project_export_unavailable" else 503, code)
                return
            self._draft_json(200, {key: result[key] for key in ("ok", "bundleBase64", "sha256", "refs", "signedCommits") if key in result})

        def _blueprint_context(self, project_id, *, include_pool=False):
            args = {"includePool": True} if include_pool else {}
            if project_id != project_store.DEFAULT_PROJECT_ID:
                with db_lock, closing(self._open_db()) as conn:
                    project = project_store.get_project(conn, project_id)
                if not project or project["archived"]:
                    raise ValueError("unknown_project")
                args.update(projectId=project_id, projectWorkspace=project["workspace_path"])
            context = draft_call("blueprint_context", **args)
            if not isinstance(context, Mapping) or context.get("ok") is not True:
                code = context.get("code") if isinstance(context, Mapping) else None
                if isinstance(code, str) and code in DRAFT_ERRORS:
                    raise ValueError(code)
                raise RuntimeError("blueprint_context_unavailable")
            if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", str(context.get("baseCommit") or "")):
                raise RuntimeError("blueprint_context_unavailable")
            if project_id != project_store.DEFAULT_PROJECT_ID and (
                    not isinstance(context.get("projectWorkspace"), str) or not context["projectWorkspace"]):
                raise ValueError("project_workspace_mismatch")
            return context

        def _cli_preview_readiness(self, wire, context, warnings, live_role, policy):
            try:
                snapshot = self._get_quota_pools_snapshot(cache_only=True)
            except _LOCAL_PROBE_ERRORS:
                snapshot = {}
            pools = snapshot.get("pools")
            if isinstance(pools, list):
                pools = {p.get("id"): p for p in pools if isinstance(p, dict) and isinstance(p.get("id"), str)}
            pools = pools if isinstance(pools, dict) else {}
            bindings = snapshot.get("bindings")
            bindings = bindings if isinstance(bindings, dict) else {}
            roles = []
            for role, mode in wire["executionModes"].items():
                model = wire["modelOverrides"].get(role)
                if model is None and role == "antigravity" and mode == "cli":
                    if callable(models_provider):
                        entry = self._get_models_snapshot().get("roles", {}).get(role, {})
                        model = model_probe._valid_model_id(entry.get("selectedModel"))
                    else:
                        model = model_probe.cached_antigravity_default_model()
                raw = (model or "").lower()
                pool_id = bindings.get(role)
                bucket = pools.get(pool_id) if isinstance(pool_id, str) else None
                bucket = bucket if isinstance(bucket, dict) else {}
                ranked = []
                if (bucket.get("status") == "ok" and not bucket.get("stale")
                        and (role != "antigravity" or raw)):
                    for window in bucket.get("subPools") or []:
                        if not isinstance(window, dict):
                            continue
                        name = str(window.get("name") or window.get("label") or "").lower()
                        score = 2 if raw and name == raw else 0
                        if role == "antigravity" and raw and not score:
                            if "argon" in raw:
                                score = int("argon" in name and "gemini" in name)
                            elif "gemini" in raw:
                                score = int("gemini" in name and "argon" not in name)
                            elif re.search(r"claude|gpt|opus|sonnet|haiku|(^|[-_/])o[134]([-_.]|$)", raw):
                                score = int(bool(re.search(r"claude|gpt|3p|opus|sonnet", name)))
                            if not score:
                                continue
                        ratio, pct = window.get("remainingRatio"), window.get("pct")
                        if type(ratio) in (int, float) and 0 <= ratio <= 1:
                            ranked.append((score, ratio * 100))
                        elif type(pct) in (int, float) and 0 <= pct <= 100:
                            ranked.append((score, pct))
                rank = max((score for score, _ in ranked), default=0)
                remaining = min((pct for score, pct in ranked if score == rank), default=None)
                if remaining is not None and remaining <= 10:
                    warnings.append({"code": "quota_low", "role": role, "remainingPercent": round(remaining, 2)})
                degraded = role == "dsh" and mode == "cli" and context.get("dshSandboxDegraded") is True
                if degraded:
                    warnings.append({"code": "dsh_windows_sandbox_degraded", "role": role})
                roles.append({"role": role, "mode": mode, "modelId": model,
                              "remainingPercent": round(remaining, 2) if remaining is not None else None,
                              "cliReady": False if degraded else (
                                  role in (context.get("cliReadyRoles") or []) if "cliReadyRoles" in context else None),
                              **({"sandboxDegraded": True} if degraded else {})})
            return {"approvalPolicy": policy, "controlRole": live_role, "roles": roles, "warnings": warnings}

        def _build_cli_draft(self, data, project_id, request_id, *, dry=False):
            snap, online, _ = self._snapshot()
            requested = data.get("approvalMode")
            live_policy = snap.get("approvalPolicy") if online and isinstance(snap, dict) else None
            live_role = (snap.get("pilot") or {}).get("controlRole") if online and isinstance(snap, dict) else None
            warnings = []

            def readiness_issue(code, **details):
                if not dry:
                    raise _DispatchRejection(code, **details)
                warnings.append({"code": code, **details})

            spec = data.get("spec")
            pool = {}
            if "spec" in data:
                if not isinstance(spec, dict):
                    raise ValueError("spec_must_be_object")
                pool = normalize_dispatch_pool(spec)
                required = ("title", "goal", "scope", "cards" if pool else "participants")
                for field in required:
                    if field not in spec:
                        raise ValueError("spec_missing_" + field)
                if set(spec) - {*required, *pool, "modelOverrides", "effortOverrides", "executionModes", "leadRole", "useProjectReadonlyMounts"}:
                    raise ValueError("spec_unknown_top_level_field")
                title = project_store._non_empty_text(spec.get("title"), "title", 160)
                prompt = project_store._non_empty_text(spec["goal"], "goal", MAX_DISPATCH_TEXT, allow_newlines=True)
                scope = project_store._non_empty_text(spec["scope"], "scope", MAX_DISPATCH_TEXT, allow_newlines=True)
            else:
                prompt = project_store._non_empty_text(data.get("prompt"), "prompt", MAX_DISPATCH_TEXT, allow_newlines=True)
            context = self._blueprint_context(project_id, include_pool=bool(pool) or dry)
            live_policy = context.get("approvalPolicy") or live_policy
            live_role = context.get("controlRole") or live_role
            for source in (data, spec or {}):
                if "leadRole" in source and (not isinstance(source["leadRole"], str)
                                              or source["leadRole"] not in lead_router.CONTROLLERS):
                    raise ValueError("bad_lead_role")
            explicit_lead = data.get("leadRole")
            spec_lead = (spec or {}).get("leadRole")
            if explicit_lead and spec_lead and explicit_lead != spec_lead:
                raise ValueError("lead_role_conflict")
            lead = explicit_lead or spec_lead or live_role
            if lead not in lead_router.CONTROLLERS:
                if production_blueprints:
                    raise _DispatchRejection("controller_binding_required")
                lead = "codex"
            if live_role in lead_router.CONTROLLERS and live_role != lead:
                details = {"requested": lead, "current": live_role, "suggestedFlag": f"--lead {live_role}"}
                if not dry:
                    raise _DispatchRejection("controller_binding_required", **details)
                warnings.append({"code": "controller_binding_required", **details})
            bp = lead_router.build_blueprint(prompt, lead_role=lead, base_commit=context["baseCommit"], project_id=project_id,
                                              blueprint_id="bp-" + request_id[6:],
                                              allow_zcode=context.get("zcodeCliEnrolled") is True)
            if project_id != project_store.DEFAULT_PROJECT_ID:
                bp["projectWorkspace"] = context["projectWorkspace"]
                use_mounts = (spec or {}).get("useProjectReadonlyMounts", True)
                if type(use_mounts) is not bool:
                    raise ValueError("invalid_readonly_mounts")
                if use_mounts:
                    from trisession.readonly_mounts import freeze_mounts

                    with db_lock, closing(self._open_db()) as conn:
                        mounts = project_store.project_readonly_mounts(conn, project_id)
                    if mounts:
                        bp["readonlyMounts"] = freeze_mounts(context["projectWorkspace"], mounts)
            bp["scope"] = prompt
            if "approvalMode" in data:
                if not isinstance(requested, str) or requested not in APPROVAL_POLICIES:
                    raise _DispatchRejection("approval_mode_mismatch", current=live_policy)
                if live_policy != requested:
                    readiness_issue("approval_mode_mismatch", requested=requested, current=live_policy)
            if pool:
                if (requested or live_policy) == "strict":
                    readiness_issue("pool_cli_policy_required")
                roles = {role for card in pool["cards"] for role in card["eligibleRoles"]}
                if pool["rescueByLead"]:
                    roles.add(lead)
                if "zcode" in roles and context.get("zcodeCliEnrolled") is not True:
                    readiness_issue("zcode_not_enrolled", role="zcode")
                missing = sorted(roles - set(context.get("cliReadyRoles") or ()))
                if missing:
                    readiness_issue("pool_cli_role_unavailable", missingRoles=missing)
                roles_in_plan = roles | {lead}
                plan = {role: "按获批小卡执行" if role != lead else "汇总批次交回并按获批范围兜底"
                        for role in sorted(roles_in_plan)}
                bp.update(title=title, goal=prompt, scope=scope, plan=plan, exclusivePaths={}, **pool)
                modes = {role: "cli" for role in sorted(roles)}
            elif "spec" in data:
                workers = spec.get("participants")
                if not isinstance(workers, list) or not 1 <= len(workers) <= 7:
                    raise ValueError("invalid_cli_participants")
                plan, exclusive = {}, {}
                for worker in workers:
                    if not isinstance(worker, dict) or set(worker) != {"role", "paths", "summary"}:
                        raise ValueError("invalid_cli_participants")
                    role, paths = worker["role"], worker["paths"]
                    if not isinstance(role, str) or role not in EXTENDED_SHARED_ROLE_NAMES or role in plan:
                        raise ValueError("invalid_cli_participants")
                    if not isinstance(paths, list) or len(paths) > 8:
                        raise ValueError("invalid_cli_write_paths")
                    paths = [normalize_exclusive_path(path) for path in paths]
                    if paths and role == lead and lead != "codex":
                        raise ValueError("invalid_cli_write_paths")
                    plan[role] = project_store._non_empty_text(worker["summary"], "summary", 3000)
                    if paths:
                        exclusive[role] = paths
                if lead not in plan or (len(plan) == 1 and lead != "codex"):
                    raise ValueError("invalid_cli_participants")
                if "zcode" in plan:
                    if "zcode" not in exclusive:
                        raise ValueError("zcode_not_enrolled")
                    if context.get("zcodeCliEnrolled") is not True:
                        readiness_issue("zcode_not_enrolled", role="zcode")
                from trisession.dispatch_spec import overlap_details

                claims = [(path, "") for paths in exclusive.values() for path in paths]
                conflicts = []
                for index, claim in enumerate(claims):
                    conflicts.extend(overlap_details([claim], claims[:index], kind="same_draft"))
                    if len(conflicts) >= 16:
                        break
                if conflicts:
                    raise _DispatchRejection("cli_write_paths_overlap", details={
                        "conflicts": conflicts[:16],
                        "conflictingPaths": list(dict.fromkeys(item["path"] for item in conflicts[:16])),
                    })
                bp.update(title=title, goal=prompt, scope=scope, plan=plan, exclusivePaths=exclusive)
            if not pool:
                with db_lock, closing(self._open_db()) as conn:
                    modes = self._execution_modes_for_draft(conn, bp)
            raw_overrides = spec.get("modelOverrides", {}) if spec is not None else {}
            raw_efforts = spec.get("effortOverrides", {}) if spec is not None else {}
            requested_modes = spec.get("executionModes", {}) if spec is not None else {}
            for opt_field, opt_val in (("modelOverrides", raw_overrides),
                                       ("effortOverrides", raw_efforts),
                                       ("executionModes", requested_modes)):
                if not isinstance(opt_val, dict):
                    raise _DispatchRejection("invalid_cli_execution_options", field=opt_field, reason="must_be_object")
            unknown_mode_roles = sorted(requested_modes.keys() - modes.keys())
            if unknown_mode_roles:
                bad_role = unknown_mode_roles[0]
                raise _DispatchRejection(
                    "invalid_cli_execution_options",
                    field="executionModes",
                    role=bad_role if bad_role in EXTENDED_SHARED_ROLE_NAMES else None,
                    value=str(bad_role)[:128],
                    allowed=sorted(modes.keys()),
                )
            allowed_modes = ["cli"] if pool else ["cli", "desktop"]
            for m_role, m_val in requested_modes.items():
                if m_val not in allowed_modes:
                    raise _DispatchRejection(
                        "invalid_cli_execution_options",
                        field="executionModes",
                        role=m_role if m_role in EXTENDED_SHARED_ROLE_NAMES else None,
                        value=m_val if isinstance(m_val, str) else None,
                        allowed=allowed_modes,
                    )
            modes.update(requested_modes)
            overrides = dict(raw_overrides)
            efforts = dict(raw_efforts)
            registered_models = context.get("modelOverrideCatalog") or {}
            registered_efforts = context.get("modelEffortCatalog") or {}
            saved_role_models = self._load_saved_role_models()
            for role in sorted(efforts.keys() - overrides.keys()):
                if modes.get(role) != "cli":
                    raise _DispatchRejection(
                        "invalid_cli_execution_options",
                        field="effortOverrides",
                        role=role if role in EXTENDED_SHARED_ROLE_NAMES else None,
                        reason="role_not_cli",
                        allowed=sorted(r for r, m in modes.items() if m == "cli"),
                    )
                role_models = list(registered_models.get(role) or ())
                role_efforts_map = registered_efforts.get(role) or {}
                saved_entry = saved_role_models.get(role)
                req_effort = efforts[role]
                if not role_models:
                    if dry:
                        if saved_entry:
                            overrides[role] = saved_entry[0]
                        else:
                            readiness_issue("model_catalog_unverified", role=role, field="effortOverrides")
                        continue
                    raise _DispatchRejection(
                        "invalid_cli_execution_options",
                        field="effortOverrides",
                        role=role if role in EXTENDED_SHARED_ROLE_NAMES else None,
                        reason="model_override_required",
                    )

                def _supports_effort(mid):
                    return req_effort in model_probe.selection_efforts(role, mid, role_efforts_map.get(mid, ()))

                auto_model = None
                if saved_entry and saved_entry[0] in role_models and _supports_effort(saved_entry[0]):
                    auto_model = saved_entry[0]
                else:
                    auto_model = next((mid for mid in role_models if _supports_effort(mid)), None)
                if auto_model is None:
                    auto_model = saved_entry[0] if (saved_entry and saved_entry[0] in role_models) else role_models[0]
                overrides[role] = auto_model
            for role, (model, effort) in saved_role_models.items():
                if modes.get(role) != "cli" or role in overrides or model not in registered_models.get(role, ()):
                    continue
                role_efforts = registered_efforts.get(role) or {}
                supported = model_probe.selection_efforts(role, model, role_efforts.get(model, ()))
                if effort in supported or effort is None and role != "zcode":
                    overrides[role] = model
                    if effort is not None:
                        efforts[role] = effort
            for role, model in overrides.items():
                models = registered_models.get(role, ())
                catalog_unavailable = dry and not models
                try:
                    if modes.get(role) != "cli" or role == "zcode" and role not in efforts:
                        raise ValueError("bad_model_override")
                    model_probe.validate_model_override(model, allowed_models=None if catalog_unavailable else models)
                except ValueError:
                    raise _DispatchRejection(
                        "bad_model_override",
                        role=role if role in EXTENDED_SHARED_ROLE_NAMES else None,
                        field="modelOverrides",
                        value=model if isinstance(model, str) else None,
                        allowed=list(models)[:32],
                    ) from None
                if catalog_unavailable:
                    readiness_issue("model_catalog_unverified", role=role, field="modelOverrides")
                known_efforts = (model_probe.REASONING_EFFORTS if catalog_unavailable else
                                 registered_efforts.get(role, {}).get(model, ()))
                allowed = model_probe.selection_efforts(role, model, known_efforts)
                if role in efforts:
                    try:
                        model_probe.validate_effort_override(efforts[role], supported_efforts=allowed)
                    except ValueError:
                        raise _DispatchRejection(
                            "bad_effort_override",
                            role=role,
                            field="effortOverrides",
                            value=efforts[role] if isinstance(efforts[role], str) else None,
                            allowed=list(allowed)[:32],
                        ) from None
            bp.update(executionModes=modes, modelOverrides=overrides, effortOverrides=efforts)
            bp["blueprintDigest"] = lead_router.compute_blueprint_digest(bp)
            wire = {key: bp[key] for key in ("title", "scope", "plan", "exclusivePaths", "baseCommit",
                    "projectId", "blueprintId", "revision", "blueprintDigest", "leadRole",
                    "modelOverrides", "effortOverrides", "executionModes")}
            wire.update({key: bp[key] for key in ("goal", "projectWorkspace", "readonlyMounts", *pool) if key in bp})
            wire.update(request_id=request_id, expectedRevision=bp["revision"],
                        workflow={key: bp[key] for key in ("complexityTier", "strategyId", "gates", "maxReviewRounds")})
            if "approvalMode" in data:
                wire["expectedApprovalPolicy"] = requested
            readiness = self._cli_preview_readiness(wire, context, warnings, live_role, live_policy) if dry else None
            return wire, prompt, readiness

        def _cli_dispatch_post(self):
            data = self._read_json_post(max_bytes=128 * 1024)
            if data is None:
                return
            request_id, project_id = data.get("requestId"), data.get("projectId")
            dry = data.get("dryRun", False)
            if (set(data) - {"requestId", "projectId", "leadRole", "approvalMode", "dryRun", "spec", "prompt"}
                    or ("spec" in data) == ("prompt" in data) or type(dry) is not bool
                    or not isinstance(request_id, str) or not re.fullmatch(r"start-[0-9a-f]{32}", request_id)
                    or not isinstance(project_id, str) or not project_store._PROJECT_ID_RE.fullmatch(project_id)):
                self._draft_error(400, "bad_cli_dispatch")
                return
            try:
                fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            except UnicodeEncodeError:
                self._draft_error(400, "invalid_dispatch_text")
                return
            try:
                with blueprint_lock:
                    with db_lock, closing(self._open_db()) as conn:
                        project = project_store.get_project(conn, project_id)
                        saved = conn.execute(
                            "SELECT dispatch_json, start_state FROM workbench_task_state WHERE request_id=?",
                            (request_id,),
                        ).fetchone()
                    if project is None or project["archived"]:
                        self._draft_error(404, "unknown_project")
                        return
                    if saved and not dry:
                        frozen = json.loads(saved[0])
                        if frozen["fingerprint"] != fingerprint:
                            self._draft_error(409, "idempotency_conflict")
                            return
                        wire = frozen["draft"]
                    else:
                        wire, original, readiness = self._build_cli_draft(data, project_id, request_id, dry=dry)
                        if production_blueprints:
                            checked = draft_call("propose_task", **wire, validate_only=True)
                            if not isinstance(checked, dict) or checked.get("ok") is not True:
                                self._draft_result(checked)
                                return
                        if dry:
                            advisories = []
                            for card in wire.get("cards", ()):
                                roles = card["eligibleRoles"]
                                if len(card["paths"]) > 6 and roles[0] == "antigravity":
                                    advisories.append({"code": "large_card_for_antigravity", "cardId": card["cardId"]})
                                if set(roles) <= {"zcode", "opencode"} and card.get("timeoutSeconds", 0) < 2100:
                                    advisories.append({"code": "slow_pool_default_timeout", "cardId": card["cardId"]})
                            self._draft_json(200, {"ok": True, "state": "preview", "blueprint": wire,
                                                   "blueprintDigest": wire["blueprintDigest"], "readiness": readiness,
                                                   **({"advisories": advisories} if advisories else {})})
                            return
                        with db_lock, closing(self._open_db()) as conn:
                            conn.execute("BEGIN IMMEDIATE")
                            project_store.reserve_cli_dispatch(
                                conn, request_id=request_id, project_id=project_id, title=wire["title"], original=original,
                                frozen={"draft": wire, "fingerprint": fingerprint},
                            )
                            usage_telemetry.upsert_draft_link(conn, request_id=request_id, state="submitting")
                            conn.commit()
                        self._publish_cli_sync(project_id, request_id)
                    if saved:
                        result = draft_call("task_draft_status", request_id=request_id)
                        if isinstance(result, dict) and result.get("ok") is True and result.get("requestId") == request_id:
                            self._cli_dispatch_reply(result, request_id)
                            return
                        if (saved[1] not in ("submitting", "submission_failed", "submission_unknown")
                                or not isinstance(result, dict) or result.get("code") != "task_draft_not_found"):
                            self._draft_error(503, "draft_status_unavailable")
                            return
                    if production_blueprints:
                        confirmation = draft_call("register_blueprint_revision", projectId=project_id,
                                                  blueprintId=wire["blueprintId"], revision=wire["revision"],
                                                  expectedRevision=0, blueprintDigest=wire["blueprintDigest"])
                        if (not isinstance(confirmation, dict) or confirmation.get("ok") is not True
                                or confirmation.get("revision") != wire["revision"]
                                or confirmation.get("blueprintDigest") != wire["blueprintDigest"]):
                            self._cli_dispatch_reply(confirmation, request_id)
                            return
                    result = draft_call("propose_task", **wire)
                    self._cli_dispatch_reply(result, request_id)
            except DispatchSpecError as exc:
                self._draft_json(DRAFT_ERRORS.get(exc.code, 400),
                                 {"ok": False, "code": exc.code, **_dispatch_details(exc.details)})
            except _DispatchRejection as exc:
                if str(exc) == "controller_binding_required":
                    self._draft_json(409, {"ok": False, "code": str(exc), "details": exc.details})
                    return
                self._draft_json(DRAFT_ERRORS.get(str(exc), 400),
                                 {"ok": False, "code": str(exc), **_dispatch_details(exc.details)})
            except ValueError as exc:
                code = str(exc)
                if code in ("goal_too_long", "scope_too_long", "prompt_too_long"):
                    code += f"_max_{MAX_DISPATCH_TEXT}"
                self._draft_error(DRAFT_ERRORS.get(code, 400), code if re.fullmatch(r"[a-z0-9_]{1,80}", code) else "bad_cli_dispatch")
            except (OSError, RuntimeError, sqlite3.Error):
                if not dry:
                    try:
                        self._set_cli_submission_state(request_id, "submission_unknown")
                    except sqlite3.Error:
                        pass
                self._draft_error(503, "draft_unavailable")

        def _set_cli_submission_state(self, request_id, state):
            with db_lock, closing(self._open_db()) as conn:
                changed = project_store.observe_cli_dispatch(conn, request_id, state)
                conn.commit()
            if changed:
                self._publish_cli_sync(*changed)

        def _cli_dispatch_reply(self, result, request_id):
            if not isinstance(result, dict) or result.get("ok") is not True:
                code = result.get("code") if isinstance(result, dict) else None
                self._set_cli_submission_state(request_id,
                    "submission_failed" if isinstance(code, str) and code in DRAFT_ERRORS else "submission_unknown")
                self._draft_result(result)
                return
            state = result.get("state")
            if state not in DRAFT_STATES or result.get("requestId") != request_id:
                self._set_cli_submission_state(request_id, "submission_unknown")
                self._draft_error(503, "draft_unavailable")
                return
            if state == "committed" and not re.fullmatch(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", str(result.get("taskId") or "")):
                self._set_cli_submission_state(request_id, "submission_unknown")
                self._draft_error(503, "draft_unavailable")
                return
            _observe_draft(result, submit=True)
            body = {"ok": True, "requestId": request_id, "state": "pending_approval" if state == "pending" else state}
            if state == "pending":
                body["nextStep"] = "请提醒用户在桌面 Team up 人工确认窗口批准起跑。"
            elif state == "committed" and isinstance(result.get("taskId"), str):
                body["taskRef"] = _canonical_task_ref(result["taskId"])
            self._draft_json(202 if state in ("pending", "queued") else 200, body)

        def _cli_profile_import_post(self) -> None:
            if not self._cli_request or user_profile_path is None or legacy_workbench_root is None:
                self._reject_post(403, "profile_import_unavailable")
                return
            data = self._read_json_post()
            if data is None:
                return
            if not set(data) <= {"source", "confirmation"} or ("source" in data and not isinstance(data["source"], str)):
                self._draft_error(400, "bad_profile_import")
                return
            try:
                profile, digest = user_profile.inspect_legacy(data.get("source"),
                                                               legacy_root=legacy_workbench_root,
                                                               current_db=Path(db_state["path"]))
                applied = "confirmation" in data
                persisted = None
                if applied:
                    with db_lock, closing(self._open_db()) as conn:
                        persisted = user_profile.apply_legacy(conn, user_profile_path, profile, digest, data["confirmation"])
            except (OSError, sqlite3.Error):
                self._draft_error(409, "profile_import_unavailable")
                return
            except ValueError as exc:
                code = str(exc) if re.fullmatch(r"user_profile_legacy_[a-z_]+|project_id_conflict", str(exc)) else "bad_profile_import"
                self._draft_error(409, code)
                return
            response = {"ok": persisted is not False, "applied": applied, "sha256": digest, **profile}
            if applied:
                response["profilePersisted"] = persisted
            if persisted is False:
                response["code"] = "profile_import_applied_persist_pending"
            self._draft_json(200, response)

        def _project_mounts(self, query=None) -> None:
            from trisession.readonly_mounts import MountError, freeze_mounts

            if not self._workbench_origin(browser_read=query is not None):
                self._draft_error(403, "origin_denied")
                return
            try:
                if query is None:
                    data = self._read_json_post()
                    if data is None:
                        return
                    if set(data) != {"project_id", "readonlyMounts"}:
                        raise ValueError("invalid_readonly_mounts")
                    params = data
                else:
                    params = self._parse_query(query, max_fields=1)
                    if set(params) != {"project_id"}:
                        raise ValueError("invalid_readonly_mounts")
                with db_lock, closing(self._open_db()) as conn:
                    project_id = params["project_id"]
                    project = project_store.get_project(conn, project_id)
                    if not project or project_id == project_store.DEFAULT_PROJECT_ID or project["archived"]:
                        self._draft_error(404, "readonly_mount_project_unavailable")
                        return
                    if query is None:
                        freeze_mounts(project["workspace_path"], params["readonlyMounts"])
                        mounts = project_store.set_project_readonly_mounts(conn, project_id, params["readonlyMounts"])
                        _synchronize_user_profile(conn)
                    else:
                        mounts = project_store.project_readonly_mounts(conn, project_id)
            except MountError as exc:
                self._draft_json(400, {"ok": False, "code": str(exc),
                                       **({"details": {"resolvedTarget": exc.resolved_target}} if exc.resolved_target else {})})
                return
            except (OSError, ValueError):
                self._draft_error(400, "invalid_readonly_mounts")
                return
            self._draft_json(200, {"ok": True, "projectId": project_id, "readonlyMounts": mounts})

        def _projects_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            allowed = {"name", "workspace_path", "project_id", "repo_branch", "readonlyMounts"}
            if not set(data) <= allowed or "name" not in data or "workspace_path" not in data:
                self._draft_error(400, "bad_project_request")
                return
            try:
                mounts = data.get("readonlyMounts")
                if mounts is not None:
                    from trisession.readonly_mounts import freeze_mounts

                    freeze_mounts(project_store._workspace_path(data["workspace_path"]), mounts)
                with db_lock, closing(self._open_db()) as conn:
                    project = project_store.create_project(
                        conn,
                        data["name"],
                        data["workspace_path"],
                        project_id=data.get("project_id"),
                        repo_branch=data.get("repo_branch", ""),
                    )
                    if mounts is not None:
                        project["readonlyMounts"] = project_store.set_project_readonly_mounts(
                            conn, project["project_id"], mounts,
                        )
                    _synchronize_user_profile(conn)
            except (OSError, ValueError) as exc:
                code = str(exc) if isinstance(exc, ValueError) else "readonly_mount_source_unverified"
                self._draft_error(409 if code == "project_id_conflict" else 400, code)
                return
            self._draft_json(201, {"ok": True, "project": project, "scope": "workbench_project",
                                   "repositoryCheck": "at_dispatch"})

        def _projects_rename_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            if not set(data) <= {"project_id", "name"} or "project_id" not in data or "name" not in data:
                self._draft_error(400, "bad_project_rename_request")
                return
            try:
                with db_lock, closing(self._open_db()) as conn:
                    project = project_store.rename_project(conn, data["project_id"], data["name"])
                    _synchronize_user_profile(conn)
            except ValueError as exc:
                code = str(exc) or "bad_project_rename_request"
                self._draft_error(404 if code == "unknown_project" else 400, code)
                return
            self._draft_json(200, {"ok": True, "project": project})

        def _projects_delete_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            if not set(data) <= {"project_id"} or "project_id" not in data:
                self._draft_error(400, "bad_project_delete_request")
                return
            try:
                with db_lock, closing(self._open_db()) as conn:
                    project = project_store.archive_project(conn, data["project_id"])
                    _synchronize_user_profile(conn)
            except ValueError as exc:
                code = str(exc) or "bad_project_delete_request"
                self._draft_error(404 if code == "unknown_project" else 400, code)
                return
            self._draft_json(200, {"ok": True, "project": project})

        def _task_messages_get(self, raw_task_ref: str, query: str) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            try:
                task_ref = _task_id_candidates(_safe_task_ref_segment(raw_task_ref))[0]
                params = self._parse_query(query, max_fields=4)
                if not set(params) <= {"project_id", "since_id", "limit"}:
                    raise ValueError("unexpected_query_param")
                project_id = params.get("project_id") or project_store.DEFAULT_PROJECT_ID
                since_raw = params.get("since_id", "0")
                limit_raw = params.get("limit", "100")
                if not re.fullmatch(r"[0-9]{1,10}", since_raw) or not re.fullmatch(r"[0-9]{1,4}", limit_raw):
                    raise ValueError("invalid_cursor_or_limit")
                since_id = int(since_raw)
                limit = int(limit_raw)
                with db_lock, closing(self._open_db()) as conn:
                    messages = project_store.list_messages(
                        conn, project_id, task_id=task_ref, since_id=since_id, limit=limit,
                    )
            except ValueError as exc:
                self._draft_error(400, str(exc) or "bad_request")
                return
            cursor = messages[-1]["id"] if messages else since_id
            self._draft_json(200, {
                "ok": True,
                "projectId": project_id,
                "taskRef": task_ref,
                "messages": messages,
                "cursor": cursor,
                "serverEpoch": server_epoch,
            })

        def _task_messages_post(self, raw_task_ref: str) -> None:
            try:
                task_ref = _task_id_candidates(_safe_task_ref_segment(raw_task_ref))[0]
            except ValueError as exc:
                if not self._workbench_origin():
                    self._reject_post(403, "draft_origin_denied")
                    return
                self._reject_post(400, str(exc))
                return
            data = self._read_json_post()
            if data is None:
                return
            allowed = {
                "project_id", "projectId", "sender_role", "senderRole",
                "kind", "msg_kind", "title", "body", "text", "content", "meta",
            }
            if not set(data) <= allowed:
                self._draft_error(400, "bad_message_request")
                return
            with db_lock, closing(self._open_db()) as conn:
                if project_store.saved_history(conn, _canonical_task_ref(task_ref)):
                    self._draft_error(409, "historical_task_readonly")
                    return
            body_text = data.get("body", data.get("text", data.get("content")))
            if not isinstance(body_text, str) or not body_text.strip():
                self._draft_error(400, "message_body_required")
                return
            project_id = data.get("project_id", data.get("projectId", project_store.DEFAULT_PROJECT_ID))
            raw_sender = data.get("sender_role", data.get("senderRole"))
            if raw_sender is not None and raw_sender != "user":
                self._draft_error(403, "browser_impersonation_denied")
                return
            raw_kind = data.get("kind", data.get("msg_kind"))
            if raw_kind is not None and raw_kind != "user_followup":
                self._draft_error(403, "browser_impersonation_denied")
                return
            sender_role = "user"
            msg_kind = "user_followup"
            title = data.get("title", "")
            raw_meta = data.get("meta")
            note_meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
            for reserved_k in (
                "receiptId", "receipt_id", "files", "checkText", "checkSummary",
                "selfCheck", "checkPassed", "actualModel", "modelId",
                "requestedModel", "citations",
            ):
                note_meta.pop(reserved_k, None)
            note_meta["deliveryMode"] = "local_workbench_note"
            note_meta["deliveredToHosts"] = False
            note_meta.pop("source", None)
            if self._cli_request:
                note_meta["source"] = "cli_agent"
            try:
                with db_lock, closing(self._open_db()) as conn:
                    if self._cli_request:
                        source = self._cli_task_lookup(conn, task_ref)
                        if source is None:
                            raise ValueError("unknown_task")
                        task_ref = source["taskRef"]
                        if source["projectId"] != project_id:
                            raise ValueError("task_project_mismatch")
                    msg = project_store.append_message(
                        conn,
                        project_id,
                        task_ref,
                        sender_role,
                        msg_kind,
                        title=title,
                        body=body_text,
                        meta=note_meta,
                    )
                event = _publish_event(
                    project_id=project_id,
                    task_id=task_ref,
                    sender_role=sender_role,
                    kind=msg_kind,
                    text=body_text,
                    meta={**note_meta, "msgId": msg["id"]},
                )
            except ValueError as exc:
                code = str(exc)
                status_code = 409 if code == "task_project_mismatch" else 404 if code in ("unknown_project", "unknown_task") else 400
                self._draft_error(status_code, code)
                return
            self._draft_json(201, {
                "ok": True,
                "message": msg,
                "event": event,
                "deliveryMode": "local_workbench_note",
                "deliveredToHosts": False,
                "serverEpoch": server_epoch,
            })

        def _cc_snapshot(self) -> dict[str, Any]:
            if cc_switch_dir is not None:
                try:
                    return cc_switch_engine.read_cc_switch_snapshot(cc_switch_dir)
                except _LOCAL_PROBE_ERRORS:
                    pass
            return {"schema": "teamup.cc_switch_snapshot.v1", "dbAvailable": False, "quotas": {}, "providersByRole": {}}

        def _live_quotas(self, snapshot: dict[str, Any] | None, *, cc_snap: dict[str, Any] | None = None) -> dict[str, Any]:
            if callable(quotas_provider):
                provided = quotas_provider()
                if isinstance(provided, dict):
                    inner = provided["quotas"] if ("quotas" in provided and isinstance(provided["quotas"], dict)) else provided
                    if inner:
                        return inner
            if cc_switch_dir is not None:
                snap_obj = cc_snap if isinstance(cc_snap, dict) else self._cc_snapshot()
                cc_quotas = snap_obj.get("quotas") or {}
                if cc_quotas:
                    return cc_quotas
            if isinstance(snapshot, dict):
                stardust = snapshot.get("stardust")
                if isinstance(stardust, dict) and isinstance(stardust.get("quota"), dict):
                    return stardust["quota"]
                if isinstance(snapshot.get("quota"), dict):
                    return snapshot["quota"]
            return {}

        def _quotas_get(self) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            snapshot, _, _ = self._snapshot()
            cc_snap = self._cc_snapshot()
            quotas = self._live_quotas(snapshot, cc_snap=cc_snap)
            merged = dict(cc_snap.get("quotas") or {})
            for role, entry in quotas.items():
                if isinstance(entry, dict):
                    merged[role] = {**(merged.get(role) or {}), **entry}
            if cc_switch_dir is not None or callable(quota_pools_provider):
                try:
                    qp_snap = self._get_quota_pools_snapshot(force_refresh=False)
                    pools_obj = qp_snap.get("pools") if isinstance(qp_snap, Mapping) else {}
                    pools_map = (
                        pools_obj
                        if isinstance(pools_obj, Mapping)
                        else {p.get("id"): p for p in (pools_obj or []) if isinstance(p, Mapping) and p.get("id")}
                    )
                    bindings_obj = qp_snap.get("bindings") if isinstance(qp_snap, Mapping) else {}
                    if isinstance(bindings_obj, Mapping):
                        for role, pid in bindings_obj.items():
                            if not pid or pid not in pools_map:
                                continue
                            pool = pools_map[pid]
                            if pool.get("stale") or pool.get("status") != "ok":
                                continue
                            cur = dict(merged.get(role) or {})
                            if cur.get("remainingRatio") is None:
                                subs = pool.get("subPools") or pool.get("windows") or []
                                ratios = []
                                for sp in subs:
                                    if not isinstance(sp, Mapping):
                                        continue
                                    rr = sp.get("remainingRatio")
                                    if type(rr) in (int, float) and 0 <= rr <= 1:
                                        ratios.append(float(rr))
                                    else:
                                        pct = sp.get("pct")
                                        if type(pct) in (int, float) and 0 <= pct <= 100:
                                            ratios.append(float(pct) / 100.0)
                                if ratios:
                                    cur["remainingRatio"] = round(min(ratios), 4)
                                    cur.setdefault("source", str(pool.get("source") or "quota_pools"))
                                    merged[role] = cur
                except _LOCAL_PROBE_ERRORS:
                    pass
            self._draft_json(200, {
                "ok": True,
                "quotas": merged,
                "dbAvailable": bool(cc_snap.get("dbAvailable")),
                "source": (
                    "cc_switch_sqlite" if cc_snap.get("dbAvailable")
                    else ("custom_provider" if callable(quotas_provider) else ("protected_snapshot" if merged else "unavailable"))
                ),
            })

        def _providers_get(self) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            cc_snap = self._cc_snapshot()
            pending = [{k: v for k, v in it.items() if k != "backupDir"} for it in switch_queue.list_items(status="pending_approval")]
            recent = [{k: v for k, v in it.items() if k != "backupDir"} for it in switch_queue.list_items()[-10:]]
            self._draft_json(200, {
                "ok": True,
                "dbAvailable": bool(cc_snap.get("dbAvailable")),
                "roles": cc_snap.get("providersByRole") or {},
                "pendingSwitches": pending,
                "recentSwitches": recent,
                "requiresHighIl": True,
            })

        def _providers_switch_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            allowed = {"role", "providerId", "provider_id", "reason", "requestedBy", "requested_by"}
            if not set(data) <= allowed:
                self._draft_error(400, "bad_provider_switch_request")
                return
            raw_role = data.get("role")
            raw_pid = data.get("providerId", data.get("provider_id", ""))
            raw_reason = data.get("reason", "")
            raw_req_by = data.get("requestedBy", data.get("requested_by", "workbench"))
            if (not isinstance(raw_role, str) or not isinstance(raw_pid, str)
                    or not isinstance(raw_reason, str) or not isinstance(raw_req_by, str)):
                self._draft_error(400, "bad_provider_switch_request")
                return
            role = raw_role.strip().lower()
            provider_id = raw_pid.strip()
            reason = raw_reason
            requested_by = raw_req_by or "workbench"
            if role not in ops_engine.ALL_HOSTS or not cc_switch_engine._SAFE_ID_RE.fullmatch(provider_id):
                self._draft_error(400, "invalid_provider_switch_target")
                return
            cc_snap = self._cc_snapshot()
            role_provs = (cc_snap.get("providersByRole") or {}).get(role) or []
            matched = next((p for p in role_provs if p.get("id") == provider_id), None)
            if matched is None:
                self._draft_error(404, "provider_not_found")
                return
            home_dir = cc_switch_dir.parent if cc_switch_dir is not None else Path.home()
            try:
                targets = cc_switch_engine.target_files_for_app_type(matched["appType"], home_dir)
                queued = switch_queue.enqueue(
                    role=role,
                    app_type=matched["appType"],
                    provider_id=provider_id,
                    provider_name=matched["name"],
                    target_files=[str(p) for p in targets],
                    requested_by=requested_by,
                    reason=reason,
                )
            except (ValueError, PermissionError) as exc:
                self._draft_error(400, str(exc) or "bad_provider_switch_request")
                return
            self._draft_json(202, {
                "ok": True,
                "status": "pending_approval",
                "applied": False,
                "requiresHighIl": True,
                "request": queued,
                "hint": policy_bridge.MANUAL_SWITCH_HINT,
            })

        def _task_manage_post(self, raw_task_ref: str) -> None:
            data = self._read_json_post()
            if data is None:
                return
            allowed = {
                "action", "targetProjectId", "target_project_id", "projectId", "project_id",
                "title", "reason", "card_id", "exclude_role", "wait_timeout",
            }
            if not set(data) <= allowed or "action" not in data:
                self._draft_error(400, "bad_task_manage_request")
                return
            action = str(data.get("action") or "").strip().lower()
            if action not in ("move", "archive", "unarchive", "delete", "rename", "cancel", "accept", "retry_card"):
                self._draft_error(400, "invalid_task_manage_action")
                return
            if self._cli_request and action not in ("rename", "archive", "unarchive", "cancel", "accept", "retry_card"):
                self._draft_error(403, "cli_access_denied")
                return
            try:
                task_ref = _safe_task_ref_segment(raw_task_ref)
                is_live_ref = task_ref.lower().startswith("live:")
                raw_base_id = _safe_task_ref_segment(task_ref[5:]) if is_live_ref else task_ref
            except ValueError as exc:
                self._draft_error(400, str(exc) or "invalid_task_id")
                return
            with db_lock, closing(self._open_db()) as conn:
                history = project_store.saved_history(conn, _canonical_task_ref(raw_base_id))
            if history and action not in ("rename", "archive", "unarchive", "delete"):
                self._draft_error(409, "historical_task_readonly")
                return
            if action == "accept":
                if not self._workbench_origin():
                    self._draft_error(403, "origin_denied")
                    return
                if set(data) != {"action"} or not re.fullmatch(r"TASK-[0-9A-F]{8}", raw_base_id):
                    self._draft_error(400, "bad_final_reapply")
                    return
                if draft_call is None:
                    self._draft_error(503, "draft_unavailable")
                    return
                try:
                    result = draft_call("task_final_reapply", task_ref=raw_base_id)
                except (RuntimeError, OSError, ValueError):
                    self._draft_error(503, "draft_unavailable")
                    return
                if (isinstance(result, dict) and result.get("ok") is True and result.get("taskRef") == raw_base_id
                        and result.get("state") in ("pending_human_approval", "approved")
                        and re.fullmatch(r"final-[0-9a-f]{24}", str(result.get("requestId") or ""))
                        and type(result.get("reapplied")) is bool):
                    if isinstance(state, SharedWindowState):
                        state.refresh_now()
                    with db_lock, closing(self._open_db()) as conn:
                        project = _resolve_effective_task_project(conn, raw_base_id, project_store.DEFAULT_PROJECT_ID)
                    self._publish_cli_sync(project, raw_base_id)
                    self._draft_json(200, {key: result[key] for key in ("ok", "taskRef", "state", "requestId", "reapplied")})
                else:
                    code = result.get("code") if isinstance(result, dict) else None
                    known = {"final_task_not_found": 404, "task_already_accepted": 409, "final_approval_not_ready": 409}
                    self._draft_error(known.get(code, 503), code if code in known else "draft_unavailable")
                return
            if action == "cancel":
                if not self._workbench_origin():
                    self._draft_error(403, "origin_denied")
                    return
                reason = data.get("reason", "")
                wait_timeout = data.get("wait_timeout", 15.0 if re.fullmatch(r"TASK-[0-9A-F]{8}", raw_base_id) else 0.0)
                if (not data.keys() <= {"action", "reason", "wait_timeout"} or not isinstance(reason, str) or len(reason) > 240
                        or type(wait_timeout) not in (int, float) or not 0.0 <= float(wait_timeout) <= 30.0
                        or not (DRAFT_ID.fullmatch(raw_base_id) or re.fullmatch(r"TASK-[0-9A-F]{8}", raw_base_id))):
                    self._draft_error(400, "bad_task_cancel")
                    return
                if draft_call is None:
                    self._draft_error(503, "draft_unavailable")
                    return
                def _task_is_cancelled_live() -> bool:
                    if isinstance(state, SharedWindowState):
                        state.refresh_now()
                    if re.fullmatch(r"TASK-[0-9A-F]{8}", raw_base_id):
                        sel_snap, _ = self._selected_task_snapshot(raw_base_id)
                        if isinstance(sel_snap, dict):
                            sel_task = sel_snap.get("task") or {}
                            if (_canonical_task_ref(str(sel_task.get("id") or "")) == raw_base_id
                                    and ((sel_task.get("stage") or {}).get("label") == "已取消"
                                         or sel_task.get("status") == "cancelled")):
                                return True
                    snap_now, online_now, _ = self._snapshot()
                    live_task = (snap_now or {}).get("task") if online_now and isinstance(snap_now, dict) else {}
                    live_id = _canonical_task_ref(str((live_task or {}).get("id") or ""))
                    return (
                        live_id == raw_base_id
                        and (((live_task or {}).get("stage") or {}).get("label") == "已取消"
                             or (live_task or {}).get("status") == "cancelled")
                    )

                deadline = time.monotonic() + float(wait_timeout)
                poll_interval = 1.0
                while True:
                    try:
                        result = draft_call("cancel_managed_task", task_ref=raw_base_id, reason=reason)
                    except (RuntimeError, OSError, ValueError):
                        if _task_is_cancelled_live():
                            self._draft_json(200, {"ok": True, "state": "cancelled", "taskRef": raw_base_id})
                            return
                        self._draft_error(503, "draft_unavailable")
                        return
                    if not (isinstance(result, dict) and result.get("code") == "cancel_stop_unconfirmed"):
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0 or sse_stop.is_set():
                        break
                    sse_stop.wait(min(poll_interval, rem))
                    poll_interval = min(2.0, poll_interval + 0.25)
                if isinstance(result, dict) and result.get("ok") is True and result.get("state") == "cancelled":
                    reply_ref = result.get("taskRef")
                    canonical = raw_base_id.lower() if DRAFT_ID.fullmatch(raw_base_id) else raw_base_id
                    if reply_ref != canonical:
                        self._draft_error(503, "draft_unavailable")
                        return
                    if DRAFT_ID.fullmatch(canonical):
                        _observe_draft({"requestId": canonical, "state": "cancelled"})
                    elif isinstance(state, SharedWindowState):
                        state.refresh_now()
                    self._draft_json(200, result)
                elif isinstance(result, dict) and result.get("code") == "task_closed":
                    if _task_is_cancelled_live():
                        self._draft_json(200, {"ok": True, "state": "cancelled", "taskRef": raw_base_id})
                    else:
                        self._draft_error(409, "task_closed")
                elif isinstance(result, dict) and result.get("code") == "cancel_stop_unconfirmed":
                    if isinstance(state, SharedWindowState):
                        state.refresh_now()
                    safe_body = {
                        "ok": False,
                        "code": "cancel_stop_unconfirmed",
                        "state": "cancel_requested",
                        "taskRef": str(result.get("taskRef") or raw_base_id),
                    }
                    if isinstance(result.get("pendingWorkers"), list):
                        safe_body["pendingWorkers"] = result["pendingWorkers"][:32]
                    self._draft_json(409, safe_body)
                elif isinstance(result, dict) and result.get("code") in (
                        "task_closed", "task_cancel_not_found", "task_cancel_task_ref_required"):
                    self._draft_error(404 if result["code"] == "task_cancel_not_found" else 409, result["code"])
                else:
                    self._draft_error(503, "draft_unavailable")
                return
            if action == "retry_card":
                if not self._workbench_origin():
                    self._draft_error(403, "origin_denied")
                    return
                card_id = data.get("card_id")
                exclude_role = data.get("exclude_role")
                reason = data.get("reason", "")
                wait_timeout = data.get("wait_timeout", 15.0)
                if (not data.keys() <= {"action", "card_id", "exclude_role", "reason", "wait_timeout"}
                        or not re.fullmatch(r"TASK-[0-9A-F]{8}", raw_base_id)
                        or not isinstance(card_id, str) or not CARD_ID.fullmatch(card_id)
                        or (exclude_role is not None and (not isinstance(exclude_role, str) or exclude_role not in POOL_ROLES))
                        or not isinstance(reason, str) or len(reason) > 240
                        or type(wait_timeout) not in (int, float) or not 0.0 <= float(wait_timeout) <= 30.0):
                    self._draft_error(400, "bad_card_retry")
                    return
                if draft_call is None:
                    self._draft_error(503, "draft_unavailable")
                    return
                deadline = time.monotonic() + float(wait_timeout)
                poll_interval = 1.0
                req_kwargs = {"task_ref": raw_base_id, "card_id": card_id, "reason": reason}
                if exclude_role is not None:
                    req_kwargs["exclude_role"] = exclude_role
                def wait_to_retry():
                    nonlocal poll_interval
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or sse_stop.is_set():
                        return False
                    if sse_stop.wait(min(poll_interval, remaining)):
                        return False
                    poll_interval = min(2.0, poll_interval + 0.25)
                    return time.monotonic() < deadline

                target_run_key = None
                while True:
                    try:
                        result = draft_call("retry_pool_card", task_ref=raw_base_id, card_id=card_id, inspect_only=True)
                        if isinstance(result, dict) and result.get("code") == "approval_ledger_busy" and wait_to_retry():
                            continue
                        break
                    except (OSError, RuntimeError):
                        if wait_to_retry():
                            continue
                        self._draft_error(503, "draft_unavailable")
                        return
                    except ValueError:
                        self._draft_error(503, "draft_unavailable")
                        return
                if isinstance(result, dict) and result.get("ok") is True:
                    if result.get("taskRef") != raw_base_id or result.get("cardId") != card_id:
                        self._draft_error(503, "draft_unavailable")
                        return
                    observed_state = result.get("state")
                    rk = result.get("targetRunKey")
                    if observed_state == "queued":
                        req_kwargs["expected_queued"] = True
                    elif observed_state in ("executing", "rescuing") and isinstance(rk, str) and re.fullmatch(r"[a-f0-9]{64}", rk):
                        target_run_key = rk
                        req_kwargs["expected_run_key"] = rk
                    else:
                        result = {"code": "pool_card_already_passed" if observed_state in ("passed", "rescued_passed")
                                  else "pool_card_not_retryable"}
                    if target_run_key or req_kwargs.get("expected_queued"):
                        while True:
                            try:
                                result = draft_call("retry_pool_card", **req_kwargs)
                            except (RuntimeError, OSError):
                                if target_run_key and wait_to_retry():
                                    continue
                                result = {"code": "card_retry_pending_drain"} if target_run_key else None
                            except ValueError:
                                result = None
                            if not (isinstance(result, dict) and result.get("code") in (
                                    "card_retry_pending_drain", "approval_ledger_busy") and target_run_key):
                                break
                            if not wait_to_retry():
                                if result.get("code") == "approval_ledger_busy":
                                    result = {"code": "card_retry_pending_drain"}
                                break
                if (isinstance(result, dict) and result.get("ok") is True
                        and result.get("taskRef") == raw_base_id
                        and result.get("cardId") == card_id
                        and result.get("state") in ("queued", "executing", "rescuing", "failed_exhausted",
                                                    "rescue_failed", "passed", "rescued_passed")):
                    if isinstance(state, SharedWindowState):
                        state.refresh_now()
                    safe_ok = {
                        "ok": True,
                        "state": result["state"],
                        "taskRef": raw_base_id,
                        "cardId": card_id,
                    }
                    if isinstance(result.get("previousRole"), str) and result["previousRole"] in POOL_ROLES:
                        safe_ok["previousRole"] = result["previousRole"]
                    if isinstance(result.get("excludedRoles"), list):
                        safe_ok["excludedRoles"] = [r for r in result["excludedRoles"] if r in POOL_ROLES][:8]
                    self._draft_json(200, safe_ok)
                elif isinstance(result, dict) and result.get("code") == "card_retry_pending_drain":
                    if isinstance(state, SharedWindowState):
                        state.refresh_now()
                    safe_body = {
                        "ok": False,
                        "code": "card_retry_pending_drain",
                        "state": "draining",
                        "taskRef": str(result.get("taskRef") or raw_base_id),
                        "cardId": str(result.get("cardId") or card_id),
                    }
                    if isinstance(result.get("activeRole"), str) and result["activeRole"] in POOL_ROLES:
                        safe_body["activeRole"] = result["activeRole"]
                    if isinstance(result.get("excludedRoles"), list):
                        safe_body["excludedRoles"] = [r for r in result["excludedRoles"] if r in POOL_ROLES][:8]
                    self._draft_json(409, safe_body)
                elif isinstance(result, dict) and result.get("code") in (
                        "task_closed", "task_cancel_not_found", "pool_task_required",
                        "pool_card_not_found", "pool_card_already_passed", "pool_card_not_retryable",
                        "pool_bad_exclude_role", "pool_no_remaining_eligible_role",
                        "pool_card_retry_limit_reached", "pool_card_state_changed", "bad_card_retry",
                        "approval_ledger_busy"):
                    code = result["code"]
                    status_code = 404 if code in ("task_cancel_not_found", "pool_card_not_found") else (
                        400 if code in ("bad_card_retry", "pool_task_required", "pool_bad_exclude_role") else 409
                    )
                    self._draft_error(status_code, code)
                else:
                    self._draft_error(503, "draft_unavailable")
                return
            if {"reason", "card_id", "exclude_role", "wait_timeout"} & data.keys():
                self._draft_error(400, "bad_task_manage_request")
                return
            if self._cli_request:
                with db_lock, closing(self._open_db()) as conn:
                    item = self._cli_task_lookup(conn, raw_base_id)
                if item is None:
                    self._draft_error(404, "unknown_task")
                    return
                task_ref = raw_base_id = item["taskRef"]
                is_live_ref = task_ref.startswith("TASK-")
            if action in ("archive", "delete"):
                with db_lock, closing(self._open_db()) as conn:
                    start = conn.execute(
                        "SELECT start_state FROM workbench_task_state WHERE task_id=?", (raw_base_id,),
                    ).fetchone()
                if start and start[0] in ("submitting", "pending", "queued"):
                    self._draft_error(409, "draft_start_pending")
                    return

            verified_live_ref = ""
            if action in ("delete", "archive") and not history:
                snapshot, online, _ = self._snapshot()
                id_cands = _task_id_candidates(task_ref)
                looks_live_id = is_live_ref or bool(
                    re.fullmatch(r"(?:TASK-[A-Za-z0-9_-]+|T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6})", raw_base_id)
                )
                if not looks_live_id and id_cands and (shared or db_state["path"] is not None):
                    try:
                        with db_lock, closing(self._open_db()) as conn:
                            placeholders = ",".join("?" for _ in id_cands)
                            looks_live_id = bool(
                                conn.execute(
                                    f"SELECT 1 FROM task_projects WHERE task_id IN ({placeholders}) LIMIT 1",
                                    id_cands,
                                ).fetchone()
                            )
                    except Exception:
                        looks_live_id = True
                snap_task = snapshot.get("task") if online and isinstance(snapshot, dict) else None
                snap_tid = str(snap_task.get("id") or "") if isinstance(snap_task, dict) else ""
                canon_req = _canonical_task_ref(raw_base_id)
                matches_live = bool(snap_tid and (raw_base_id == snap_tid or canon_req == _canonical_task_ref(snap_tid)))
                if looks_live_id and production_blueprints and re.fullmatch(r"TASK-[0-9A-F]{8}", canon_req):
                    selected, _ = self._selected_task_snapshot(canon_req)
                    if not selected:
                        self._draft_error(409, "live_task_status_unverified")
                        return
                    snap_task = selected["task"]
                    matches_live = True
                    verified_live_ref = canon_req
                if looks_live_id and not matches_live and (not online or not isinstance(snapshot, dict)):
                    self._draft_error(409, "live_task_status_unverified")
                    return
                if matches_live:
                    stage_obj = snap_task.get("stage") if isinstance(snap_task.get("stage"), dict) else {}
                    stage = str(stage_obj.get("label") or "").strip()
                    lifecycle = str(snap_task.get("lifecycle") or snap_task.get("state") or snap_task.get("status") or "").lower()
                    if lifecycle not in _TERMINAL_TASK_STATES and stage not in _TERMINAL_PHASES:
                        err = "active_live_task_cannot_delete" if action == "delete" else "active_live_task_cannot_archive"
                        self._draft_error(409, err)
                        return

            manage_id = verified_live_ref or (raw_base_id if is_live_ref else task_ref)
            if history:
                manage_id = _canonical_task_ref(manage_id)
            title = str(data.get("title") or "")
            proj_arg = data.get("projectId", data.get("project_id"))
            target_proj = data.get("targetProjectId", data.get("target_project_id"))
            if action == "rename":
                if not isinstance(data.get("title"), str) or not isinstance(proj_arg, str) or target_proj is not None:
                    self._draft_error(400, "bad_task_manage_request")
                    return
                snap, online, _ = self._snapshot()
                snap_task = snap.get("task") if online and isinstance(snap, dict) else None
                current_ref = _canonical_task_ref(str(snap_task.get("id", ""))) if isinstance(snap_task, dict) else ""
                manage_id = _canonical_task_ref(manage_id)
                active_tasks = (snap.get("activeTasks") or []) if online and isinstance(snap, dict) else []
                active_entry = next((item for item in active_tasks
                                     if isinstance(item, dict) and item.get("taskRef") == manage_id), None)

            def check_source_project(conn):
                if proj_arg is not None:
                    if not isinstance(proj_arg, str) or not project_store._PROJECT_ID_RE.fullmatch(proj_arg):
                        raise ValueError("invalid_project_id")
                    if _resolve_effective_task_project(conn, manage_id, proj_arg) != proj_arg:
                        raise ValueError("project_id_mismatch")

            try:
                if action == "move":
                    if not isinstance(target_proj, str) or not target_proj.strip():
                        raise ValueError("invalid_project_id")
                    clean_target = target_proj.strip()
                    with lead_session_lock, db_lock, closing(self._open_db()) as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        check_source_project(conn)
                        state_rec = project_store.move_task_to_project(
                            conn, manage_id, clean_target, title=title,
                        )
                        _move_discussions_locked(conn, manage_id, clean_target)
                        conn.commit()
                        _move_discussion_caches_locked(manage_id, clean_target)
                        bus.reassign_task_project(_task_id_candidates(manage_id), clean_target)
                else:
                    with db_lock, closing(self._open_db()) as conn:
                        if action == "rename":
                            conn.execute("BEGIN IMMEDIATE")
                            candidates = _task_id_candidates(raw_base_id)
                            if current_ref == manage_id:
                                candidates = tuple(dict.fromkeys((*candidates, *_task_id_candidates(str(snap_task["id"])))))
                            places = ",".join("?" for _ in candidates)
                            states = dict(conn.execute(
                                f"SELECT task_id, project_id FROM workbench_task_state WHERE task_id IN ({places})",
                                candidates,
                            ))
                            owners = dict(conn.execute(
                                f"SELECT task_id, project_id FROM task_projects WHERE task_id IN ({places})",
                                candidates,
                            ))
                            if manage_id.startswith("TASK-") and not (states or owners or manage_id == current_ref or active_entry):
                                raise ValueError("unknown_task")
                            projected_project = (snap_task.get("projectId") or snap.get("projectId")
                                                 if manage_id == current_ref else (active_entry or {}).get("projectId"))
                            bound = set(states.values()) or set(owners.values())
                            if not bound and manage_id.startswith("TASK-"):
                                bound = {projected_project or project_store.DEFAULT_PROJECT_ID}
                            if bound and bound != {proj_arg}:
                                raise ValueError("project_id_mismatch")
                            manage_id = next((key for key in candidates if key in states), manage_id)
                            state_rec = project_store.rename_workbench_task(conn, manage_id, proj_arg, data["title"])
                            conn.commit()
                        else:
                            if verified_live_ref:
                                candidates = tuple(dict.fromkeys((verified_live_ref, *_task_id_candidates(task_ref))))
                                places = ",".join("?" for _ in candidates)
                                stored = {row[0] for row in conn.execute(
                                    f"SELECT task_id FROM workbench_task_state WHERE task_id IN ({places}) "
                                    f"UNION SELECT task_id FROM task_projects WHERE task_id IN ({places})",
                                    candidates * 2,
                                )}
                                manage_id = next((key for key in candidates if key in stored), verified_live_ref)
                            check_source_project(conn)
                        if action in ("archive", "unarchive"):
                            state_rec = project_store.set_task_archived(
                                conn, manage_id, action == "archive",
                                project_id=proj_arg.strip() if isinstance(proj_arg, str) and proj_arg.strip() else None,
                                title=title,
                            )
                        elif action == "delete":
                            state_rec = project_store.delete_workbench_task(
                                conn, manage_id,
                                project_id=proj_arg.strip() if isinstance(proj_arg, str) and proj_arg.strip() else None,
                            )
            except ValueError as exc:
                code = str(exc) or "bad_task_manage_request"
                self._draft_error(409 if code in ("project_id_mismatch", "task_deleted") else 404 if code in ("unknown_project", "unknown_task") else 400, code)
                return
            except (OSError, sqlite3.Error):
                self._draft_error(503, "task_management_unavailable")
                return

            self._draft_json(200, {
                "ok": True,
                "action": action,
                "taskId": manage_id,
                "state": state_rec,
            })

        def _lead_plan_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            allowed = {
                "prompt", "message", "messages", "project_id", "projectId",
                "task_id", "taskId", "task_ref", "taskRef",
                "previous_plan", "previousPlan",
                "pinned_roles", "pinnedRoles",
                "target_roles", "targetRoles",
            }
            if not set(data) <= allowed:
                self._draft_error(400, "bad_lead_plan_request")
                return
            messages = data.get("messages")
            if "messages" in data and messages is not None:
                if not isinstance(messages, list) or len(messages) > MAX_DRAFT_CHAT_MESSAGES:
                    self._draft_error(400, "invalid_lead_messages")
                    return
                for turn in messages:
                    if not isinstance(turn, dict):
                        self._draft_error(400, "invalid_lead_messages")
                        return
                    turn_role = turn.get("role")
                    turn_content = turn.get("content")
                    if turn_role not in ("user", "assistant") or not isinstance(turn_content, str):
                        self._draft_error(400, "invalid_lead_messages")
                        return
                    if len(turn_content) > MAX_DRAFT_CHAT_CHARS:
                        self._draft_error(400, "invalid_lead_messages")
                        return
            prompt = data.get("prompt", data.get("message"))
            if prompt is None and isinstance(messages, list):
                for turn in reversed(messages):
                    if turn.get("role") == "user" and turn.get("content", "").strip():
                        prompt = turn["content"]
                        break
            project_id = data.get("project_id", data.get("projectId", project_store.DEFAULT_PROJECT_ID))
            explicit_task = data.get("task_id", data.get("taskId", data.get("task_ref", data.get("taskRef"))))
            previous_plan = data.get("previous_plan", data.get("previousPlan"))
            pinned_roles = data.get("pinned_roles", data.get("pinnedRoles"))
            target_roles = data.get("target_roles", data.get("targetRoles"))
            snapshot, _, _ = self._snapshot()
            quotas = self._live_quotas(snapshot)
            try:
                if not isinstance(project_id, str) or not project_store._PROJECT_ID_RE.match(project_id):
                    raise ValueError("invalid_project_id")
                if explicit_task is not None:
                    task_id = project_store._validate_task_id(explicit_task)
                else:
                    task_id = ""
                plan = lead_router.plan_task_dispatch(
                    prompt,
                    quotas=quotas,
                    previous_plan=previous_plan,
                    pinned_roles=pinned_roles,
                    target_roles=target_roles,
                    local_planner=lead_planner,
                )
                if not task_id:
                    for sub in plan.get("subtasks") or []:
                        ho = sub.get("handoff") if isinstance(sub, dict) else None
                        if isinstance(ho, dict) and isinstance(ho.get("taskRef"), str) and ho["taskRef"]:
                            task_id = ho["taskRef"]
                            break
                if not task_id:
                    snap_task = snapshot.get("task") if isinstance(snapshot, dict) else None
                    if isinstance(snap_task, dict) and isinstance(snap_task.get("id"), str) and snap_task["id"]:
                        task_id = snap_task["id"]
                    else:
                        task_id = "TASK-00000000"
                thinking_event = _publish_event(
                    project_id=project_id,
                    task_id=task_id,
                    sender_role="codex",
                    kind="lead_thinking",
                    text=plan["thinkingSummary"],
                    meta={
                        "plannerUsed": plan["plannerUsed"],
                        "scope": plan["scope"],
                        "warnings": list(plan["warnings"]),
                    },
                )
                plan_event = _publish_event(
                    project_id=project_id,
                    task_id=task_id,
                    sender_role="codex",
                    kind="lead_plan",
                    text=f"{plan['title']}（{plan['scope']}）",
                    meta={
                        "title": plan["title"],
                        "scope": plan["scope"],
                        "plannerUsed": plan["plannerUsed"],
                        "warnings": list(plan["warnings"]),
                        "subtasks": list(plan["subtasks"]),
                    },
                )
            except (ValueError, TypeError) as exc:
                self._draft_error(400, str(exc) or "bad_lead_plan_request")
                return
            self._draft_json(200, {
                "ok": True,
                "plan": plan,
                "events": [thinking_event, plan_event],
            })

        def _require_live_snapshot_task(
            self,
            *,
            project_id: str | None,
            task_ref: str | None,
        ) -> tuple[dict[str, Any], str, str] | None:
            snapshot, online, _ = self._snapshot()
            if not isinstance(snapshot, dict):
                self._draft_error(503, "snapshot_unavailable")
                return None
            if not online:
                self._draft_error(503, "snapshot_stale")
                return None
            live_task = snapshot.get("task") if isinstance(snapshot.get("task"), dict) else {}
            live_task_id = str(live_task.get("id") or "").strip()
            if not live_task_id:
                self._draft_error(409, "no_active_task")
                return None
            active_entry = None
            if task_ref is not None and task_ref != live_task_id:
                active_entry = next((item for item in snapshot.get("activeTasks", [])
                                     if item.get("taskRef") == task_ref), None)
                if not active_entry:
                    self._draft_error(409, "task_id_mismatch")
                    return None
                snapshot, _ = self._selected_task_snapshot(task_ref)
                if not snapshot:
                    self._draft_error(503, "snapshot_unavailable")
                    return None
                live_task, live_task_id = snapshot["task"], task_ref
            trusted_project_id = (
                str((active_entry or {}).get("projectId") or snapshot.get("projectId") or live_task.get("projectId") or "").strip()
                or project_store.DEFAULT_PROJECT_ID
            )
            try:
                with db_lock, closing(self._open_db()) as conn:
                    trusted_project_id = _resolve_effective_task_project(conn, live_task_id, trusted_project_id)
            except (sqlite3.Error, OSError):
                self._draft_error(503, "task_project_unavailable")
                return None
            if project_id is not None and project_id != trusted_project_id:
                self._draft_error(409, "project_id_mismatch")
                return None
            return snapshot, live_task_id, trusted_project_id

        def _lead_discuss_post(self) -> None:
            data = self._read_json_post(max_bytes=MAX_DRAFT_CHAT_BYTES)
            if data is None:
                return
            allowed = {
                "messages", "message", "prompt", "mode",
                "project_id", "projectId",
                "task_id", "taskId", "task_ref", "taskRef",
                "discussion_id", "discussionId",
                "discussion_state", "discussionState",
                "preferred_roles", "preferredRoles",
                "lead_role",
            }
            if not set(data) <= allowed:
                self._draft_error(400, "bad_lead_discuss_request")
                return
            mode = data.get("mode", "discuss")
            selected_lead = data.get("lead_role")
            if "lead_role" in data and selected_lead not in ("codex", "antigravity"):
                self._draft_error(400, "bad_lead_role")
                return
            if mode not in ("discuss", "bakeoff"):
                self._draft_error(400, "invalid_discuss_mode")
                return
            raw_messages = data.get("messages")
            raw_prompt = data.get("prompt", data.get("message"))
            messages_list: list[dict[str, str]] = []
            if "messages" in data and raw_messages is not None:
                if not isinstance(raw_messages, list) or not (1 <= len(raw_messages) <= MAX_DRAFT_CHAT_MESSAGES):
                    self._draft_error(400, "invalid_discuss_messages")
                    return
                last_user_idx = -1
                for idx, turn in enumerate(raw_messages):
                    if isinstance(turn, dict) and turn.get("role") == "user" and isinstance(turn.get("content"), str) and turn["content"].strip():
                        last_user_idx = idx
                if last_user_idx < 0:
                    self._draft_error(400, "invalid_discuss_messages")
                    return
                for idx, turn in enumerate(raw_messages):
                    if not isinstance(turn, dict):
                        self._draft_error(400, "invalid_discuss_messages")
                        return
                    t_role = turn.get("role")
                    t_content = turn.get("content")
                    if t_role not in ("user", "assistant") or not isinstance(t_content, str):
                        self._draft_error(400, "invalid_discuss_messages")
                        return
                    norm = _normalize_discuss_turn_text(t_content, is_final_user_turn=(idx == last_user_idx))
                    if norm is None:
                        self._draft_error(400, "invalid_discuss_messages")
                        return
                    if norm:
                        messages_list.append({"role": t_role, "content": norm})
            elif raw_prompt is not None:
                norm = _normalize_discuss_turn_text(raw_prompt, is_final_user_turn=True)
                if not norm:
                    self._draft_error(400, "invalid_discuss_messages")
                    return
                messages_list = [{"role": "user", "content": norm}]
            if not any(t["role"] == "user" for t in messages_list):
                self._draft_error(400, "invalid_discuss_messages")
                return

            project_id = data.get("project_id", data.get("projectId", project_store.DEFAULT_PROJECT_ID))
            if not isinstance(project_id, str) or not project_store._PROJECT_ID_RE.match(project_id):
                self._draft_error(400, "invalid_project_id")
                return
            explicit_task = data.get("task_id", data.get("taskId", data.get("task_ref", data.get("taskRef"))))
            task_id = ""
            if explicit_task is not None and explicit_task != "":
                try:
                    task_id = project_store._validate_task_id(explicit_task)
                except ValueError:
                    self._draft_error(400, "invalid_task_id")
                    return

            worker_roles = SHARED_ROLE_NAMES.keys() - {"codex"}
            raw_pref = data.get("preferred_roles", data.get("preferredRoles"))
            preferred_roles: list[str] | None = None
            if raw_pref is not None:
                if (not isinstance(raw_pref, list)
                        or len(raw_pref) > len(SHARED_ROLE_NAMES) * 2
                        or any(not isinstance(r, str) or r.strip().lower() not in worker_roles for r in raw_pref)):
                    self._draft_error(400, "invalid_preferred_roles")
                    return
                preferred_roles = list(dict.fromkeys(r.strip().lower() for r in raw_pref))

            if task_id:
                verified = self._require_live_snapshot_task(project_id=project_id, task_ref=task_id)
                if verified is None:
                    return
                snapshot, task_id, project_id = verified
            else:
                if project_id != project_store.DEFAULT_PROJECT_ID:
                    with db_lock, closing(self._open_db()) as conn:
                        known = {p["project_id"] for p in project_store.list_projects(conn, include_archived=False)}
                    if project_id not in known:
                        self._draft_error(404, "unknown_project")
                        return
                snapshot, _, _ = self._snapshot()

            explicit_disc = data.get("discussion_id", data.get("discussionId"))
            discussion_id = ""
            if explicit_disc is not None and explicit_disc != "":
                if (
                    not isinstance(explicit_disc, str)
                    or not re.fullmatch(r"[A-Za-z0-9_:-]{4,64}", explicit_disc.strip())
                    or re.fullmatch(r"(?:TASK-[0-9A-F]{8}|T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6})", explicit_disc.strip())
                ):
                    self._draft_error(400, "invalid_discussion_id")
                    return
                discussion_id = explicit_disc.strip()

            try:
                client_disc_state = _parse_client_discussion_state(
                    data.get("discussion_state", data.get("discussionState"))
                )
            except (ValueError, TypeError):
                self._draft_error(400, "invalid_discussion_state")
                return

            quotas = self._live_quotas(snapshot)
            budget = float(lead_request_budget_sec) if isinstance(lead_request_budget_sec, (int, float)) and lead_request_budget_sec > 0 else 25.0
            started_mono = time.monotonic()
            req_deadline = started_mono + budget
            resolved_pins = _resolve_lead_cli_pins() if enable_local_lead_cli else None
            first_turn_sig = hashlib.sha256(messages_list[0]["content"].encode("utf-8")).hexdigest()[:16]
            disc_scope = discussion_id or first_turn_sig
            cache_key = (project_id, task_id or "", disc_scope, mode, selected_lead)
            disc_state_key = f"{project_id}|{task_id or ''}|{disc_scope}"
            try:
                ingress_seq, effective_prior_state, folded_state, ingress_state = _begin_disc_state_ingress(
                    disc_state_key,
                    messages_list,
                    client_disc_state,
                    has_explicit_disc_id=bool(discussion_id),
                )
            except (OSError, ValueError, sqlite3.Error) as exc:
                if str(exc) == "project_id_mismatch":
                    self._draft_error(409, "project_id_mismatch")
                    return
                self._draft_error(503, "discussion_state_unavailable")
                return
            if ingress_state.get("dispatchLocked"):
                _publish_event(
                    project_id=project_id, task_id=task_id or "TASK-00000000", sender_role="codex",
                    kind="lead_summary", text="讨论已暂停派工。",
                    meta={"subkind": "lead_discuss_state", "discussionId": disc_scope,
                          "stateSeq": ingress_seq, "discussionState": ingress_state},
                )
            expected_prefix_sha = lead_router.compute_prefix_sha256(
                lead_router.LEAD_DISCUSS_STATIC_PREFIX,
                lead_router._extract_pinned_spec(messages_list, mode=mode),
            )
            if len(messages_list) == 1:
                cached_resume_sid = ""
                cached_controller = ""
                with lead_session_lock:
                    lead_session_cache.pop(cache_key, None)
            else:
                with lead_session_lock:
                    cached_entry = lead_session_cache.get(cache_key)
                    cached_ctrl = str(cached_entry.get("controller") or "").strip().lower() if isinstance(cached_entry, dict) else ""
                    if (isinstance(cached_entry, dict)
                            and cached_ctrl == "antigravity"
                            and cached_entry.get("prefixSha256") == expected_prefix_sha):
                        cached_resume_sid = str(cached_entry.get("sessionId") or "")
                        cached_controller = cached_ctrl
                    else:
                        lead_session_cache.pop(cache_key, None)
                        cached_resume_sid = ""
                        cached_controller = ""
            try:
                result = lead_router.discuss_with_lead(
                    messages_list,
                    mode=mode,
                    lead_role=selected_lead,
                    quotas=quotas,
                    preferred_roles=preferred_roles,
                    local_discusser=lead_discusser,
                    enable_local_cli=bool(enable_local_lead_cli),
                    cli_pins=resolved_pins,
                    cli_public_dir=Path(shared_config_dir)
                    if shared_config_dir is not None and lead_cli_pins is None else None,
                    require_pin=bool(enable_local_lead_cli and lead_discusser is None),
                    resume_session_id=cached_resume_sid,
                    resume_controller=cached_controller,
                    discussion_state=effective_prior_state,
                    deadline=req_deadline,
                    timeout_sec=min(lead_router.DEFAULT_DISCUSS_TIMEOUT_SEC, budget),
                )
            except TimeoutError:
                with lead_session_lock:
                    lead_session_cache.pop(cache_key, None)
                if ingress_state.get("dispatchLocked"):
                    sync_tid = task_id or "TASK-00000000"
                    _publish_event(
                        project_id=project_id,
                        task_id=sync_tid,
                        sender_role="codex",
                        kind="lead_summary",
                        text="讨论已暂停派工（请求超时，已保留暂停限制）。",
                        meta={
                            "subkind": "lead_discuss_state",
                            "discussionId": disc_scope,
                            "stateSeq": ingress_seq,
                            "discussionState": {**ingress_state, "discussionId": disc_scope, "stateSeq": ingress_seq},
                        },
                    )
                _record_backend_telemetry(
                    category="lead",
                    action="discuss",
                    project_id=project_id,
                    task_id=task_id,
                    mode=mode,
                    outcome="timeout",
                    reason_code="lead_timeout",
                    duration_ms=int((time.monotonic() - started_mono) * 1000),
                    source="protected_backend",
                    entity_id=disc_scope,
                )
                self._draft_error(504, "lead_timeout")
                return
            except (ValueError, TypeError) as exc:
                _record_backend_telemetry(
                    category="lead",
                    action="discuss",
                    project_id=project_id,
                    task_id=task_id,
                    mode=mode,
                    outcome="error",
                    reason_code=str(exc) or "bad_lead_discuss_request",
                    duration_ms=int((time.monotonic() - started_mono) * 1000),
                    source="protected_backend",
                    entity_id=disc_scope,
                )
                self._draft_error(400, str(exc) or "bad_lead_discuss_request")
                return

            if time.monotonic() >= req_deadline:
                with lead_session_lock:
                    lead_session_cache.pop(cache_key, None)
                if ingress_state.get("dispatchLocked"):
                    sync_tid = task_id or "TASK-00000000"
                    _publish_event(
                        project_id=project_id,
                        task_id=sync_tid,
                        sender_role="codex",
                        kind="lead_summary",
                        text="讨论已暂停派工（请求超时，已保留暂停限制）。",
                        meta={
                            "subkind": "lead_discuss_state",
                            "discussionId": disc_scope,
                            "stateSeq": ingress_seq,
                            "discussionState": {**ingress_state, "discussionId": disc_scope, "stateSeq": ingress_seq},
                        },
                    )
                _record_backend_telemetry(
                    category="lead",
                    action="discuss",
                    project_id=project_id,
                    task_id=task_id,
                    mode=mode,
                    outcome="timeout",
                    reason_code="lead_timeout",
                    duration_ms=int((time.monotonic() - started_mono) * 1000),
                    source="protected_backend",
                    entity_id=disc_scope,
                )
                self._draft_error(504, "lead_timeout")
                return

            try:
                final_seq, final_state, superseded = _finalize_disc_state(
                    disc_state_key,
                    ingress_seq,
                    folded_state,
                )
            except (OSError, ValueError, sqlite3.Error) as exc:
                if str(exc) == "project_id_mismatch":
                    self._draft_error(409, "project_id_mismatch")
                    return
                self._draft_error(503, "discussion_state_unavailable")
                return
            result["discussionState"] = {
                **final_state,
                "discussionId": disc_scope,
                "stateSeq": final_seq,
            }
            if final_state.get("dispatchLocked"):
                result["readyToDispatch"] = False
                result["bakeoffSuggested"] = False
                result["dispatchDraft"] = None
                result["bakeoffDraft"] = None
            if superseded:
                warnings_list = list(result.get("warnings") or [])
                warnings_list.append("检测到较新讨论状态，旧请求响应已自动按最新约束收口。")
                result["warnings"] = warnings_list

            cache_hints = result.get("cacheHints") if isinstance(result.get("cacheHints"), dict) else {}
            with lead_session_lock:
                try:
                    _assert_discussion_owner_locked(disc_state_key)
                except (OSError, ValueError, sqlite3.Error) as exc:
                    if str(exc) == "project_id_mismatch":
                        self._draft_error(409, "project_id_mismatch")
                    else:
                        self._draft_error(503, "discussion_state_unavailable")
                    return
                if cache_hints.get("shouldResetSession") or result.get("source") == "rules_fallback":
                    lead_session_cache.pop(cache_key, None)
                elif (
                    result.get("source") == "local_cli"
                    and result.get("controllerUsed") == "antigravity"
                    and cache_hints.get("returnedSessionId")
                ):
                    if len(lead_session_cache) >= 64 and cache_key not in lead_session_cache:
                        lead_session_cache.pop(next(iter(lead_session_cache)))
                    lead_session_cache[cache_key] = {
                        "sessionId": str(cache_hints["returnedSessionId"]),
                        "prefixSha256": str(cache_hints.get("prefixSha256") or expected_prefix_sha),
                        "controller": "antigravity",
                    }
                else:
                    lead_session_cache.pop(cache_key, None)

            if not task_id:
                live_snap_tid = (
                    str(snapshot["task"].get("id") or "").strip()
                    if isinstance(snapshot, dict) and isinstance(snapshot.get("task"), dict)
                    else ""
                )
                bo_draft = result.get("bakeoffDraft")
                bo_tid = bo_draft.get("taskRef") if isinstance(bo_draft, dict) else None
                if isinstance(bo_tid, str) and bo_tid and bo_tid != live_snap_tid:
                    task_id = bo_tid
                else:
                    task_id = "TASK-00000000"

            sender_role = (
                result["controllerUsed"]
                if result.get("controllerUsed") in SHARED_ROLE_NAMES
                else "codex"
            )
            _record_backend_telemetry(
                category="lead",
                action="discuss",
                project_id=project_id,
                task_id=task_id,
                role=sender_role if result.get("controllerUsed") in SHARED_ROLE_NAMES else "rules",
                mode=result["mode"],
                outcome="reused" if cache_hints.get("sessionReused") else "ok",
                duration_ms=int((time.monotonic() - started_mono) * 1000),
                source="protected_backend",
                entity_id=disc_scope,
                meta={
                    "prefixSha256": str(cache_hints.get("prefixSha256") or ""),
                    "contextRatio": float(cache_hints.get("contextRatio") or 0.0),
                    "sessionReused": bool(cache_hints.get("sessionReused")),
                    "readyToDispatch": bool(result["readyToDispatch"]),
                    "source": str(result["source"]),
                    "controllerUsed": str(result["controllerUsed"]),
                },
            )
            event = _publish_event(
                project_id=project_id,
                task_id=task_id,
                sender_role=sender_role,
                kind="lead_summary",
                text=result["reply"],
                meta={
                    "subkind": "lead_discuss",
                    "leadRole": selected_lead or "codex",
                    "discussionId": disc_scope,
                    "stateSeq": final_seq,
                    "mode": result["mode"],
                    "source": result["source"],
                    "controllerUsed": result["controllerUsed"],
                    "title": result["title"],
                    "suggestedRoles": list(result["suggestedRoles"]),
                    "bakeoffSuggested": bool(result["bakeoffSuggested"]),
                    "readyToDispatch": bool(result["readyToDispatch"]),
                    "discussionState": result.get("discussionState"),
                    "warnings": list(result["warnings"]),
                    "bakeoffDraft": result.get("bakeoffDraft"),
                    "dispatchDraft": result.get("dispatchDraft"),
                },
            )
            self._draft_json(200, {
                "ok": True,
                "discussion": result,
                "event": event,
            })

        def _load_role_proposal_readonly(
            self,
            task_ref: str,
            role: str,
            *,
            allowed_paths: Iterable[str] | None = None,
            lead_role: str = "codex",
        ) -> dict[str, Any]:
            if role == lead_role:
                return {"files": [], "truncated": False, "diffMode": "none"}
            allowed_set = {str(p).strip() for p in (allowed_paths or ()) if isinstance(p, str) and p.strip()}
            if readable_diff_fn is not None or diff_repo_resolver is not None:
                try:
                    resolved = self._resolve_readable_diff_files(task_ref, role)
                    if resolved is not None:
                        safe_files, bounded_truncated = resolved
                        if allowed_set:
                            safe_files = [
                                item for item in safe_files
                                if isinstance(item, dict) and str(item.get("path") or "").strip() in allowed_set
                            ]
                        return {
                            "files": safe_files,
                            "truncated": bool(bounded_truncated),
                            "diffMode": "readable",
                        }
                except (ValueError, TypeError, GitOutputLimitError, OSError):
                    pass
            return {"files": [], "truncated": False, "diffMode": "none"}

        def _lead_bakeoff_summary_post(self) -> None:
            data = self._read_json_post(max_bytes=MAX_DRAFT_CHAT_BYTES)
            if data is None:
                return
            allowed = {
                "task_ref", "taskRef", "task_id", "taskId",
                "project_id", "projectId",
                "lead_role", "leadRole",
                "roles", "participants", "prompt",
            }
            if not set(data) <= allowed:
                self._draft_error(400, "bad_bakeoff_summary_request")
                return
            project_id = data.get("project_id", data.get("projectId"))
            if project_id is not None and (not isinstance(project_id, str) or not project_store._PROJECT_ID_RE.match(project_id)):
                self._draft_error(400, "invalid_project_id")
                return
            raw_task_ref = data.get("task_ref", data.get("taskRef", data.get("task_id", data.get("taskId"))))
            task_ref: str | None = None
            if raw_task_ref is not None:
                try:
                    task_ref = project_store._validate_task_id(raw_task_ref)
                except ValueError:
                    self._draft_error(400, "invalid_task_id")
                    return
            raw_lead_role = data.get("lead_role", data.get("leadRole"))
            explicit_lead_role: str | None = None
            if raw_lead_role is not None:
                if not isinstance(raw_lead_role, str) or raw_lead_role.strip().lower() not in lead_router.CONTROLLERS:
                    self._draft_error(400, "bad_lead_role")
                    return
                explicit_lead_role = raw_lead_role.strip().lower()
            raw_prompt = data.get("prompt", "")
            if raw_prompt == "":
                prompt = ""
            else:
                norm_prompt = _normalize_discuss_turn_text(raw_prompt, is_final_user_turn=True)
                if norm_prompt is None:
                    self._draft_error(400, "invalid_bakeoff_prompt")
                    return
                prompt = norm_prompt

            verified = self._require_live_snapshot_task(project_id=project_id, task_ref=task_ref)
            if verified is None:
                return
            snapshot, live_task_id, trusted_project_id = verified

            task_obj = snapshot.get("task") if isinstance(snapshot.get("task"), dict) else {}
            bakeoff_meta = task_obj.get("bakeoff") if isinstance(task_obj.get("bakeoff"), dict) else {}
            snap_lead_raw = str(bakeoff_meta.get("leadRole") or task_obj.get("leadRole") or "codex").strip().lower()
            lead_role = explicit_lead_role or (snap_lead_raw if snap_lead_raw in lead_router.CONTROLLERS else "codex")
            worker_roles = SHARED_ROLE_NAMES.keys() - {lead_role}

            raw_roles = data.get("roles", data.get("participants"))
            requested_roles: list[str] | None = None
            if raw_roles is not None:
                if (not isinstance(raw_roles, list)
                        or not raw_roles
                        or len(raw_roles) > len(SHARED_ROLE_NAMES)
                        or any(not isinstance(r, str) or r.strip().lower() not in worker_roles for r in raw_roles)):
                    self._draft_error(400, "invalid_bakeoff_roles")
                    return
                requested_roles = list(dict.fromkeys(r.strip().lower() for r in raw_roles))

            budget = float(lead_request_budget_sec) if isinstance(lead_request_budget_sec, (int, float)) and lead_request_budget_sec > 0 else 25.0
            req_deadline = time.monotonic() + budget

            agent_map: dict[str, dict[str, Any]] = {}
            for agent in snapshot.get("agents") or ():
                if isinstance(agent, dict):
                    aid = str(agent.get("id") or "").strip().lower()
                    if aid in worker_roles:
                        agent_map[aid] = agent

            proposals: dict[str, dict[str, Any]] = {}
            sealed_proposals_loaded = False
            if callable(bakeoff_proposals_provider):
                try:
                    provided = bakeoff_proposals_provider(task_ref=live_task_id, roles=requested_roles)
                except (OSError, ValueError, RuntimeError):
                    self._draft_error(503, "bakeoff_proposals_unavailable")
                    return
                if isinstance(provided, dict) and provided.get("ok") is False:
                    code = str(provided.get("code") or "not_a_bakeoff_task")
                    self._draft_error(409 if code == "not_a_bakeoff_task" else 503, code)
                    return
                raw_prop_map = provided.get("proposals") if isinstance(provided, dict) and isinstance(provided.get("proposals"), dict) else provided
                if not isinstance(raw_prop_map, dict) or not raw_prop_map:
                    self._draft_error(409, "not_a_bakeoff_task")
                    return
                proposals = {
                    k: dict(v) for k, v in raw_prop_map.items()
                    if isinstance(k, str) and isinstance(v, dict)
                    and (requested_roles is None or k.strip().lower() in requested_roles)
                }
                sealed_proposals_loaded = True
            elif callable(draft_call):
                try:
                    board_res = draft_call(
                        "board_bakeoff_proposals",
                        deployment_id=deployment_id,
                        task_ref=live_task_id,
                    )
                except (OSError, ValueError, RuntimeError):
                    board_res = None
                if isinstance(board_res, dict):
                    if board_res.get("ok") is not True:
                        code = str(board_res.get("code") or "not_a_bakeoff_task")
                        if code == "unknown_op" and (readable_diff_fn is not None or diff_repo_resolver is not None):
                            board_res = None
                        else:
                            self._draft_error(409 if code == "not_a_bakeoff_task" else 503, code)
                            return
                if isinstance(board_res, dict):
                    raw_prop_map = board_res.get("proposals")
                    if not isinstance(raw_prop_map, dict):
                        self._draft_error(503, "bakeoff_proposals_unavailable")
                        return
                    for role_key, raw_prop in raw_prop_map.items():
                        if not isinstance(role_key, str) or not isinstance(raw_prop, dict):
                            continue
                        r_norm = role_key.strip().lower()
                        if r_norm not in worker_roles:
                            continue
                        if requested_roles is not None and r_norm not in requested_roles:
                            continue
                        files_list: list[dict[str, Any]] = []
                        raw_files = raw_prop.get("files") if isinstance(raw_prop.get("files"), list) else []
                        for fitem in raw_files:
                            if isinstance(fitem, dict) and isinstance(fitem.get("path"), str):
                                files_list.append({
                                    "path": fitem["path"],
                                    "status": str(fitem.get("status") or "added"),
                                    "contentText": str(fitem.get("contentText") or ""),
                                    "truncated": bool(fitem.get("truncated", False)),
                                })
                        proposals[r_norm] = {
                            "state": str(raw_prop.get("state") or (agent_map.get(r_norm, {}).get("activity") or {}).get("state") or ""),
                            "returned": bool(raw_prop.get("returned", False)),
                            "receipts": list(agent_map.get(r_norm, {}).get("receipts") or []),
                            "assignment": dict(agent_map.get(r_norm, {}).get("assignment") or {}),
                            "files": files_list,
                            "truncated": bool(raw_prop.get("truncated", False)),
                            "diffMode": "sealed_bakeoff_proposal",
                        }
                    sealed_proposals_loaded = True

            if not sealed_proposals_loaded:
                if not (isinstance(bakeoff_meta, dict) and bakeoff_meta.get("enabled") is True):
                    self._draft_error(409, "not_a_bakeoff_task")
                    return
                if readable_diff_fn is None and diff_repo_resolver is None:
                    self._draft_error(503, "bakeoff_proposals_unavailable")
                    return
                prop_paths = bakeoff_meta.get("proposalPaths") if isinstance(bakeoff_meta.get("proposalPaths"), dict) else {}
                if requested_roles is not None:
                    participants = [r for r in requested_roles if r in agent_map]
                else:
                    raw_part_list = list(bakeoff_meta.get("participants") or agent_map.keys())
                    if lead_role == "antigravity" and "codex" in prop_paths and "codex" not in raw_part_list:
                        raw_part_list.append("codex")
                    participants = lead_router.derive_bakeoff_authors(
                        raw_part_list,
                        lead_role=lead_role,
                        exclusive_paths=prop_paths or None,
                    )
                for role in participants:
                    if role == lead_role or role not in agent_map:
                        continue
                    if time.monotonic() >= req_deadline:
                        self._draft_error(504, "bakeoff_summary_timeout")
                        return
                    agent = agent_map.get(role) or {}
                    act = agent.get("activity") if isinstance(agent.get("activity"), dict) else {}
                    allowed_paths = prop_paths.get(role) if isinstance(prop_paths.get(role), list) else None
                    diff_info = self._load_role_proposal_readonly(
                        live_task_id, role, allowed_paths=allowed_paths, lead_role=lead_role,
                    )
                    proposals[role] = {
                        "state": str(act.get("state") or ""),
                        "receipts": list(agent.get("receipts") or []),
                        "assignment": dict(agent.get("assignment") or {}) if isinstance(agent.get("assignment"), dict) else {},
                        **diff_info,
                    }

            if time.monotonic() >= req_deadline:
                self._draft_error(504, "bakeoff_summary_timeout")
                return

            quotas = self._live_quotas(snapshot)
            resolved_pins = _resolve_lead_cli_pins() if enable_local_lead_cli else None
            try:
                result = lead_router.synthesize_bakeoff(
                    snapshot,
                    proposals,
                    prompt=prompt,
                    quotas=quotas,
                    local_synthesizer=lead_synthesizer,
                    enable_local_cli=bool(enable_local_lead_cli),
                    cli_pins=resolved_pins,
                    cli_public_dir=Path(shared_config_dir)
                    if shared_config_dir is not None and lead_cli_pins is None else None,
                    require_pin=bool(enable_local_lead_cli and lead_synthesizer is None),
                    deadline=req_deadline,
                    timeout_sec=min(lead_router.DEFAULT_DISCUSS_TIMEOUT_SEC, max(0.05, req_deadline - time.monotonic())),
                    lead_role=lead_role,
                )
            except TimeoutError:
                _record_backend_telemetry(
                    category="bakeoff",
                    action="summary",
                    project_id=trusted_project_id,
                    task_id=live_task_id,
                    mode=lead_role,
                    outcome="timeout",
                    reason_code="bakeoff_summary_timeout",
                )
                self._draft_error(504, "bakeoff_summary_timeout")
                return
            except (ValueError, TypeError) as exc:
                self._draft_error(409, str(exc) or "bakeoff_summary_unavailable")
                return

            if time.monotonic() >= req_deadline:
                _record_backend_telemetry(
                    category="bakeoff",
                    action="summary",
                    project_id=trusted_project_id,
                    task_id=live_task_id,
                    mode=lead_role,
                    outcome="timeout",
                    reason_code="bakeoff_summary_timeout",
                )
                self._draft_error(504, "bakeoff_summary_timeout")
                return

            sender_role = (
                result["controllerUsed"]
                if result.get("controllerUsed") in SHARED_ROLE_NAMES
                else lead_role
            )
            bo_cache = result.get("cacheHints") if isinstance(result.get("cacheHints"), dict) else {}
            _record_backend_telemetry(
                category="bakeoff",
                action="summary",
                project_id=trusted_project_id,
                task_id=live_task_id,
                role=sender_role if result.get("controllerUsed") in SHARED_ROLE_NAMES else "rules",
                outcome="ok",
                meta={
                    "prefixSha256": str(bo_cache.get("prefixSha256") or ""),
                    "participantCount": len(result.get("participants") or []),
                    "recommendedRole": str(result.get("recommendedRole") or ""),
                    "source": str(result.get("source") or ""),
                },
            )
            event = _publish_event(
                project_id=trusted_project_id,
                task_id=live_task_id,
                sender_role=sender_role,
                kind="lead_summary",
                text=result["summary"],
                meta={
                    "subkind": "bakeoff_summary",
                    "taskRef": live_task_id,
                    "source": result["source"],
                    "controllerUsed": result["controllerUsed"],
                    "participants": list(result["participants"]),
                    "recommendation": result["recommendation"],
                    "recommendedRole": result["recommendedRole"],
                    "comparison": list(result["comparison"]),
                    "warnings": list(result["warnings"]),
                },
            )
            self._draft_json(200, {
                "ok": True,
                "bakeoff": result,
                "event": event,
                "serverEpoch": server_epoch,
            })

        def _zcode_profile_dir(self) -> Path | None:
            if not shared_config_dir:
                return None
            prof = Path(shared_config_dir).parent / "zcode-profile"
            return prof if prof.is_dir() else None

        def _load_saved_role_models(self) -> dict[str, tuple[str, str | None]]:
            with db_lock, closing(self._open_db()) as conn:
                return {role: (model, effort) for role, model, effort in conn.execute(
                    "SELECT role, model_id, effort FROM workbench_role_models"
                ) if role in ops_engine.EXTENDED_HOSTS and isinstance(model, str) and model}

        def _get_models_snapshot(self) -> dict[str, Any]:
            zprof = self._zcode_profile_dir()
            base: dict[str, Any]
            if callable(models_provider):
                data = _call_with_supported_kwargs(
                    models_provider, cc_switch_dir=cc_switch_dir, zcode_profile_dir=zprof,
                )
                base = dict(data) if isinstance(data, Mapping) else {"schema": "teamup.model_probe.v1", "probedAt": "", "roles": {}}
            else:
                try:
                    base = model_probe.probe_host_models(
                        cc_switch_dir=cc_switch_dir, zcode_profile_dir=zprof,
                        public_dir=Path(shared_config_dir) if shared_config_dir else None,
                    )
                except (OSError, ValueError, sqlite3.Error):
                    base = {"schema": "teamup.model_probe.v1", "probedAt": "", "roles": {}}
            saved = self._load_saved_role_models()
            roles_obj = base.get("roles")
            if isinstance(roles_obj, dict):
                merged_roles: dict[str, Any] = {}
                for rk, info in roles_obj.items():
                    if not isinstance(info, Mapping):
                        continue
                    entry = dict(info)
                    ov, eff = saved.get(rk, (None, None))
                    entry.pop("quotaKeyRef", None)
                    entry.pop("effortSelectionDigest", None)
                    if ov:
                        try:
                            if (not model_probe.supports_model_selection(rk, entry, ov, eff)
                                    or entry.get("stale") or not entry.get("availableModels")):
                                raise ValueError("role_has_no_current_model_override")
                            model_probe.validate_model_override(ov, allowed_models=entry["availableModels"])
                        except ValueError:
                            ov = None
                    entry["workbenchOverride"] = bool(ov)
                    entry["selectedModel"] = ov or entry.get("defaultModel")
                    model = model_probe._model_entry(entry.get("availableModels") or (), entry["selectedModel"])
                    supported = model_probe.selection_efforts(rk, ov, model.get("supportedEfforts") or (),
                                                               locked=model.get("effortLocked"))
                    if not ov or eff not in supported:
                        eff = None
                    if rk == "zcode" and eff is None:
                        entry["workbenchOverride"] = False
                    entry["selectedEffort"] = eff or model.get("defaultEffort") or (
                        entry.get("defaultEffort") if not ov else None
                    )
                    entry["workbenchEffortOverride"] = eff is not None
                    merged_roles[rk] = entry
                base["roles"] = merged_roles
            return base

        def _maybe_auto_renew_kimi(self, snap, *, quota_revision=None):
            nonlocal kimi_auto_last_attempt

            pools = snap.get("pools")
            pool = pools.get(kimi_renewal.POOL_ID) if isinstance(pools, Mapping) else None
            if (not shared_config_dir or not isinstance(pool, Mapping) or pool.get("reauthRole") != "kimicode"
                    or pool.get("status") != "refresh_pending"):
                return None
            cc_dir = Path(cc_switch_dir) if cc_switch_dir is not None else cc_switch_engine.default_cc_switch_dir()
            try:
                if not quota_pool.managed_kimi_available(cc_dir):
                    return None
                with kimi_auto_lock:
                    with login_lock:
                        active = kimi_login.get("state") in ("active", "refreshing")
                        if active and kimi_login.get("mode") == "renew":
                            fields = ("loginReceipt", "role", "poolId", "mode", "region", "pollExpiresAt")
                            return {"state": "active", **{key: kimi_login[key] for key in fields}}
                    if active or time.monotonic() - kimi_auto_last_attempt < 90:
                        if not active:
                            with login_lock:
                                if kimi_login.get("state") == "failed" and kimi_login.get("mode") == "renew":
                                    return {"state": "failed", "errorCode": kimi_login.get("errorCode")}
                        return None
                    profile = kimi_renewal.managed_profile(Path.home())
                    force_on_401 = (pool.get("note") or pool.get("errorNote")) == "credential_rejected_401"
                    force = {"force_on_401": True} if force_on_401 else {}
                    if not kimi_renewal.due_for_renewal(profile, **force):
                        return {"state": "failed", "errorCode": "kimi_renewal_required"}
                    if force_on_401:
                        if not quota_revision or quota_pool._kimi_credential_revision(cc_dir) != quota_revision:
                            return None
                        force["expected_digest"] = kimi_renewal.credential_digest(profile)
                        if quota_pool._kimi_credential_revision(cc_dir) != quota_revision:
                            return None
                    renewal = self._start_managed_kimi_login(profile.region, "renew", auto=True, **force)
                    if renewal.get("errorCode") == "credential_confirmation_required":
                        return None
                    kimi_auto_last_attempt = time.monotonic()
                    return renewal
            except _LOCAL_PROBE_ERRORS:
                return {"state": "failed", "errorCode": "credential_dialog_unavailable"}

        def _get_quota_pools_snapshot(self, *, force_refresh: bool = False, cache_only: bool = False,
                                      auto_renew: bool = True, wait_renewal_sec: float = 0) -> dict[str, Any]:
            zprof = self._zcode_profile_dir()
            data = None
            revision = None
            if auto_renew and not cache_only:
                cc_dir = Path(cc_switch_dir) if cc_switch_dir is not None else cc_switch_engine.default_cc_switch_dir()
                revision = quota_pool._kimi_credential_revision(cc_dir)
            if callable(quota_pools_provider):
                data = _call_with_supported_kwargs(
                    quota_pools_provider,
                    force_refresh=force_refresh,
                    cache_only=cache_only,
                    cc_switch_dir=cc_switch_dir,
                    zcode_profile_dir=zprof,
                )
            if not isinstance(data, Mapping):
                data = quota_pool.read_quota_pools(
                    cc_switch_dir=cc_switch_dir, zcode_profile_dir=zprof,
                    force_refresh=force_refresh, cache_only=cache_only,
                )
            snap = dict(data)
            if auto_renew and not cache_only:
                renewal = self._maybe_auto_renew_kimi(snap, quota_revision=revision)
                if renewal:
                    if wait_renewal_sec > 0 and renewal.get("state") == "active":
                        with login_lock:
                            receipt = renewal.get("loginReceipt")
                            finished = kimi_login.get("finished") if receipt == kimi_login.get("loginReceipt") else None
                        if finished is not None and finished.wait(min(6.0, wait_renewal_sec)):
                            with login_lock:
                                if receipt == kimi_login.get("loginReceipt"):
                                    keys = ("state", "errorCode", "quotaRefreshed")
                                    renewal = {**renewal, **{key: kimi_login[key] for key in keys if key in kimi_login}}
                            if renewal.get("quotaRefreshed") is True:
                                snap = self._get_quota_pools_snapshot(auto_renew=False)
                    snap["kimiRenewal"] = {"mode": "renew", "poolId": kimi_renewal.POOL_ID, **renewal}
            return snap

        def _execution_modes_for_draft(self, conn, draft):
            plan = draft["plan"]
            lead = draft.get("leadRole", "codex")
            paths = draft.get("exclusivePaths") or {}
            if (draft.get("projectId", project_store.DEFAULT_PROJECT_ID) != project_store.DEFAULT_PROJECT_ID
                    and not any(paths.get(role) for role in plan if role != lead or role == "codex")):
                raise ValueError("external_write_paths_required")
            workers = set(plan) & EXECUTION_MODE_ROLES
            if lead != "codex" or (len(plan) != 1 and "codex" not in paths):
                workers.discard(lead)
            if "codex" in workers and lead != "codex" and "codex" not in paths:
                workers.discard("codex")
            if draft.get("blueprintId"):
                workers &= set(paths) | ({"codex"} if len(plan) == 1 else set())
            saved = dict(conn.execute("SELECT role, mode FROM workbench_host_modes"))
            return {role: saved.get(role, "cli") for role in sorted(workers)}

        def _host_modes_body(self):
            with db_lock, closing(self._open_db()) as conn:
                saved = dict(conn.execute("SELECT role, mode FROM workbench_host_modes"))
            snap, online, _ = self._snapshot()
            sessions = {
                row.get("id"): row for row in (snap.get("bindingSessions") or ()) if isinstance(row, dict)
            } if online and isinstance(snap, dict) else {}
            result = {}
            for role in sorted(EXECUTION_MODE_ROLES):
                live = sessions.get(role) or {}
                mode = saved.get(role, "cli")
                cli = live.get("cliReady") is True
                desktop = live.get("desktopReady") is True
                result[role] = {"mode": mode, "cliReady": cli, "desktopReady": desktop,
                                "desktopReason": "" if desktop else "桌面端未连接，请完成换绑或切回 CLI"}
            return {"ok": True, "roles": result}

        def _host_modes_post(self):
            data = self._read_json_post()
            if data is None:
                return
            role, mode = data.get("role"), data.get("mode")
            if set(data) != {"role", "mode"} or not isinstance(role, str) or role not in EXECUTION_MODE_ROLES or mode not in ("cli", "desktop"):
                self._draft_error(400, "bad_execution_mode")
                return
            with db_lock, closing(self._open_db()) as conn:
                conn.execute("INSERT INTO workbench_host_modes(role, mode) VALUES (?, ?) "
                             "ON CONFLICT(role) DO UPDATE SET mode = excluded.mode", (role, mode))
                conn.commit()
                _synchronize_user_profile(conn)
            self._draft_json(200, self._host_modes_body())

        def _load_blueprint_record(self, blueprint_id: str) -> dict[str, Any] | None:
            with db_lock, closing(self._open_db()) as conn:
                row = conn.execute(
                    "SELECT blueprint_json FROM workbench_blueprints WHERE blueprint_id = ?",
                    (blueprint_id,),
                ).fetchone()
            if row and isinstance(row[0], str):
                try:
                    loaded = json.loads(row[0])
                    if isinstance(loaded, dict):
                        return loaded
                except json.JSONDecodeError:
                    return None
            return None

        def _register_blueprint(self, bp, previous_revision):
            if not production_blueprints:
                return True
            try:
                result = draft_call("register_blueprint_revision", projectId=bp["projectId"],
                                    blueprintId=bp["blueprintId"], revision=bp["revision"],
                                    expectedRevision=previous_revision, blueprintDigest=bp["blueprintDigest"])
            except (OSError, RuntimeError, ValueError):
                result = None
            if isinstance(result, Mapping):
                if (result.get("ok") is True and result.get("revision") == bp["revision"]
                        and result.get("blueprintDigest") == bp["blueprintDigest"]):
                    return True
                if result.get("code") == "blueprint_revision_conflict":
                    self._draft_error(409, "blueprint_revision_conflict")
                    return False
            self._draft_error(503, "blueprint_registry_unavailable")
            return False

        def _lead_blueprint_post(self) -> None:
            data = self._read_json_post(max_bytes=MAX_TASK_DRAFT_BYTES)
            if data is None:
                return
            allowed = {
                "prompt", "project_id", "projectId", "task_ref", "taskRef",
                "lead_role", "leadRole", "strategy_id", "strategyId",
                "base_commit", "baseCommit",
            }
            if not set(data) <= allowed:
                self._draft_error(400, "bad_blueprint_request")
                return
            prompt = data.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                self._draft_error(400, "blueprint_prompt_required")
                return
            if len(prompt.strip()) > MAX_DISPATCH_TEXT:
                self._draft_error(400, "prompt_too_long_max_8000")
                return
            raw_pid = data.get("project_id", data.get("projectId"))
            if raw_pid is not None and not isinstance(raw_pid, str):
                self._draft_error(400, "invalid_project_id")
                return
            project_id = (raw_pid.strip() if isinstance(raw_pid, str) and raw_pid.strip() else project_store.DEFAULT_PROJECT_ID)
            raw_tref = data.get("task_ref", data.get("taskRef"))
            if raw_tref is not None and not isinstance(raw_tref, str):
                self._draft_error(400, "invalid_task_id")
                return
            task_ref = raw_tref.strip() if isinstance(raw_tref, str) else ""
            if task_ref:
                try:
                    task_ref = _safe_task_ref_segment(task_ref)
                except ValueError:
                    self._draft_error(400, "invalid_task_id")
                    return
            raw_lead = data.get("lead_role", data.get("leadRole"))
            lead_role: str | None = None
            if raw_lead is not None:
                if not isinstance(raw_lead, str) or raw_lead.strip().lower() not in lead_router.CONTROLLERS:
                    self._draft_error(400, "bad_lead_role")
                    return
                lead_role = raw_lead.strip().lower()
            raw_sid = data.get("strategy_id", data.get("strategyId"))
            if raw_sid is not None and not isinstance(raw_sid, str):
                self._draft_error(400, "invalid_strategy_id")
                return
            strategy_id = raw_sid.strip().lower() if isinstance(raw_sid, str) and raw_sid.strip() else None
            raw_base = data.get("base_commit", data.get("baseCommit"))
            if raw_base is not None and not isinstance(raw_base, str):
                self._draft_error(400, "invalid_base_commit")
                return
            base_commit = raw_base.strip() if isinstance(raw_base, str) else ""
            context = None
            if production_blueprints:
                try:
                    context = self._blueprint_context(project_id)
                except ValueError as exc:
                    code = str(exc)
                    self._draft_error(DRAFT_ERRORS.get(code, 400), code)
                    return
                except (OSError, RuntimeError):
                    context = None
                if (not isinstance(context, Mapping) or context.get("ok") is not True
                        or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", str(context.get("baseCommit") or ""))):
                    self._draft_error(503, "blueprint_context_unavailable")
                    return
                if base_commit and base_commit != context["baseCommit"]:
                    self._draft_error(409, "worktree_base_mismatch")
                    return
                base_commit = context["baseCommit"]

            snap_val, _, _ = self._snapshot()
            quotas = self._live_quotas(snap_val) if isinstance(snap_val, dict) else {}
            models_snap = self._get_models_snapshot()
            try:
                allow_zcode = bool(context and context.get("zcodeCliEnrolled") is True)
                if production_blueprints and not allow_zcode and "zcode" in lead_router._blueprint_worker_mentions(prompt)[0]:
                    raise ValueError("zcode_not_enrolled")
                bp = lead_router.build_blueprint(
                    prompt,
                    lead_role=lead_role,
                    strategy_id=strategy_id,
                    base_commit=base_commit,
                    project_id=project_id,
                    quotas=quotas,
                    models=models_snap,
                    allow_zcode=allow_zcode,
                )
                if context and project_id != project_store.DEFAULT_PROJECT_ID:
                    from trisession.readonly_mounts import freeze_mounts

                    bp["projectWorkspace"] = context["projectWorkspace"]
                    with db_lock, closing(self._open_db()) as conn:
                        mounts = project_store.project_readonly_mounts(conn, project_id)
                    if mounts:
                        bp["readonlyMounts"] = freeze_mounts(context["projectWorkspace"], mounts)
                saved_models = self._load_saved_role_models()
                if production_blueprints:
                    with db_lock, closing(self._open_db()) as conn:
                        bp["executionModes"] = self._execution_modes_for_draft(conn, bp)
                roles_cat = models_snap.get("roles") if isinstance(models_snap, Mapping) else {}
                bp_lead = bp.get("leadRole")
                is_strict = isinstance(snap_val, Mapping) and snap_val.get("approvalPolicy") == "strict"
                seeded = False
                registered = context.get("modelOverrideCatalog", {}) if isinstance(context, Mapping) else {}
                if not is_strict and isinstance(registered, Mapping):
                    registered_efforts = context.get("modelEffortCatalog", {}) if isinstance(context, Mapping) else {}
                    if not isinstance(registered_efforts, Mapping):
                        registered_efforts = {}
                    for rk, (mid, effort) in saved_models.items():
                        if mid not in (registered.get(rk) or ()):
                            continue
                        if (rk == bp_lead or rk not in (bp.get("exclusivePaths") or {})
                                or (production_blueprints and bp["executionModes"].get(rk) != "cli")):
                            continue
                        rcat = roles_cat.get(rk) if isinstance(roles_cat, Mapping) else None
                        if not isinstance(rcat, Mapping) or not model_probe.supports_model_selection(rk, rcat, mid, effort):
                            continue
                        avail = rcat.get("availableModels") or []
                        if not avail:
                            continue
                        try:
                            clean_mid = model_probe.validate_model_override(mid, allowed_models=avail)
                        except ValueError:
                            continue
                        if effort is not None:
                            model = model_probe._model_entry(avail, clean_mid)
                            worker_efforts = registered_efforts.get(rk)
                            registered_levels = worker_efforts.get(clean_mid, ()) if isinstance(worker_efforts, Mapping) else ()
                            supported = model_probe.selection_efforts(rk, clean_mid, model.get("supportedEfforts", ()),
                                                                       locked=model.get("effortLocked"))
                            if (effort not in supported
                                    or effort not in model_probe.selection_efforts(rk, clean_mid, registered_levels)):
                                continue
                            bp.setdefault("effortOverrides", {})[rk] = effort
                        bp.setdefault("modelOverrides", {})[rk] = clean_mid
                        seeded = True
                if seeded or production_blueprints:
                    bp["blueprintDigest"] = lead_router.compute_blueprint_digest(bp)
            except ValueError as exc:
                self._draft_error(400, str(exc) or "bad_blueprint_request")
                return

            now_ts = int(time.time())
            bp_wire = json.dumps(bp, ensure_ascii=False)
            with blueprint_lock, db_lock, closing(self._open_db()) as conn:
                conn.execute(
                    "INSERT INTO workbench_blueprints (blueprint_id, project_id, task_ref, revision, blueprint_json, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(blueprint_id) DO UPDATE SET project_id=excluded.project_id, task_ref=excluded.task_ref, "
                    "revision=excluded.revision, blueprint_json=excluded.blueprint_json, updated_at=excluded.updated_at",
                    (bp["blueprintId"], bp["projectId"], task_ref, int(bp["revision"]), bp_wire, now_ts),
                )
                if not self._register_blueprint(bp, 0):
                    return
                conn.commit()

            self._draft_json(200, {
                "ok": True,
                "blueprint": bp,
                **bp,
                "serverEpoch": server_epoch,
            })

        def _lead_blueprint_revise_post(self) -> None:
            data = self._read_json_post(max_bytes=MAX_DRAFT_CHAT_BYTES)
            if data is None:
                return
            allowed = {
                "blueprintId", "blueprint_id",
                "expectedRevision", "expected_revision",
                "strategyId", "strategy_id",
                "leadRole", "lead_role",
                "inlineComments", "inline_comments",
                "mutations",
            }
            if not set(data) <= allowed:
                self._draft_error(400, "bad_blueprint_revision")
                return
            bp_id = data.get("blueprintId", data.get("blueprint_id"))
            if not isinstance(bp_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{3,64}", bp_id.strip()):
                self._draft_error(400, "invalid_blueprint_id")
                return
            bp_id = bp_id.strip()
            exp_rev = data.get("expectedRevision", data.get("expected_revision"))
            if type(exp_rev) is not int or exp_rev < 1:
                self._draft_error(400, "invalid_expected_revision")
                return
            raw_lead = data.get("leadRole", data.get("lead_role"))
            if raw_lead is not None and (not isinstance(raw_lead, str) or raw_lead.strip().lower() not in lead_router.CONTROLLERS):
                self._draft_error(400, "bad_lead_role")
                return
            lead_role = raw_lead.strip().lower() if isinstance(raw_lead, str) else None
            raw_sid = data.get("strategyId", data.get("strategy_id"))
            strategy_id = raw_sid.strip().lower() if isinstance(raw_sid, str) and raw_sid.strip() else None
            inline_comments = data.get("inlineComments", data.get("inline_comments"))
            mutations = data.get("mutations")
            if mutations is not None and not isinstance(mutations, Mapping):
                self._draft_error(400, "invalid_blueprint_mutations")
                return

            models_snap = self._get_models_snapshot()
            with blueprint_lock:
                current = self._load_blueprint_record(bp_id)
                if current is None:
                    self._draft_error(404, "blueprint_not_found")
                    return
                try:
                    updated = lead_router.revise_blueprint(
                        current,
                        expected_revision=exp_rev,
                        strategy_id=strategy_id,
                        lead_role=lead_role,
                        inline_comments=inline_comments,
                        mutations=mutations,
                        models=models_snap,
                    )
                except ValueError as exc:
                    code = str(exc) or "bad_blueprint_revision"
                    if code == "blueprint_revision_conflict":
                        self._draft_json(409, {
                            "ok": False,
                            "code": "blueprint_revision_conflict",
                            "currentRevision": int(current.get("revision") or 1),
                        })
                        return
                    if code == "hard_gate_cannot_be_disabled":
                        self._draft_error(403, "hard_gate_cannot_be_disabled")
                        return
                    self._draft_error(400, code)
                    return

                now_ts = int(time.time())
                if production_blueprints:
                    with db_lock, closing(self._open_db()) as conn:
                        updated["executionModes"] = self._execution_modes_for_draft(conn, updated)
                    modes = updated["executionModes"]
                    for field in ("modelOverrides", "effortOverrides"):
                        if field in updated:
                            updated[field] = {role: value for role, value in updated[field].items() if modes.get(role) == "cli"}
                    updated["blueprintDigest"] = lead_router.compute_blueprint_digest(updated)
                bp_wire = json.dumps(updated, ensure_ascii=False)
                with db_lock, closing(self._open_db()) as conn:
                    cur = conn.execute(
                        "UPDATE workbench_blueprints SET revision = ?, blueprint_json = ?, updated_at = ? "
                        "WHERE blueprint_id = ? AND revision = ?",
                        (int(updated["revision"]), bp_wire, now_ts, bp_id, exp_rev),
                    )
                    if cur.rowcount != 1:
                        row = conn.execute(
                            "SELECT revision FROM workbench_blueprints WHERE blueprint_id = ?",
                            (bp_id,),
                        ).fetchone()
                        self._draft_json(409, {
                            "ok": False,
                            "code": "blueprint_revision_conflict",
                            "currentRevision": int(row[0]) if row else int(current.get("revision") or 1),
                        })
                        return
                    if not self._register_blueprint(updated, exp_rev):
                        return
                    conn.commit()

            self._draft_json(200, {
                "ok": True,
                "blueprint": updated,
                "diffSummary": updated.get("diffSummary"),
                **updated,
                "serverEpoch": server_epoch,
            })

        def _drafts_pending_get(self, query: str) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            try:
                params = self._parse_query(query, max_fields=2)
                if not set(params) <= {"project_id", "projectId"}:
                    raise ValueError("unexpected_query_param")
                project_id = (params.get("project_id") or params.get("projectId") or "").strip() or None
                if project_id is not None and not project_store._PROJECT_ID_RE.match(project_id):
                    raise ValueError("invalid_project_id")
            except ValueError as exc:
                self._draft_error(400, str(exc) or "bad_request")
                return

            raw_items: list[Any] = []
            if callable(pending_drafts_provider):
                try:
                    provided = _call_with_supported_kwargs(
                        pending_drafts_provider,
                        project_id=project_id,
                    )
                    if isinstance(provided, Mapping) and isinstance(provided.get("drafts"), list):
                        raw_items = list(provided["drafts"])
                    elif isinstance(provided, list):
                        raw_items = list(provided)
                except (OSError, ValueError, RuntimeError):
                    self._draft_error(503, "pending_drafts_unavailable")
                    return
            elif callable(draft_call):
                try:
                    # Strictly Medium read-only summary op; never invoke High card RPCs here.
                    res = draft_call("pending_drafts_summary", **({"project_id": project_id} if project_id else {}))
                    if isinstance(res, Mapping) and res.get("ok") is True and isinstance(res.get("drafts"), list):
                        raw_items = list(res["drafts"])
                    elif production_blueprints:
                        self._draft_error(503, "pending_drafts_unavailable")
                        return
                except (OSError, ValueError, RuntimeError, TypeError):
                    self._draft_error(503, "pending_drafts_unavailable")
                    return

            now_ts = time.time()
            sanitized: list[dict[str, Any]] = []
            for item in raw_items:
                clean_item = _sanitize_pending_draft_item(item, now=now_ts, project_filter=project_id)
                if clean_item is not None:
                    sanitized.append(clean_item)
                if len(sanitized) >= 16:
                    break

            self._draft_json(200, {
                "ok": True,
                "drafts": sanitized,
                "count": len(sanitized),
                "serverEpoch": server_epoch,
            })

        def _task_gate_decide_post(self, raw_task_ref: str, raw_gate_id: str) -> None:
            data = self._read_json_post()
            if data is None:
                return
            gate_id = unquote(raw_gate_id).strip().lower()
            if gate_id in ("gate1", "gate4"):
                self._draft_error(403, "high_il_required")
                return
            if gate_id not in ("gate2", "gate3"):
                self._draft_error(400, "bad_gate_id")
                return
            try:
                task_ref = _canonical_task_ref(_task_id_candidates(_safe_task_ref_segment(raw_task_ref))[0])
            except ValueError as exc:
                self._draft_error(400, str(exc) or "invalid_task_id")
                return

            allowed = {
                "decision", "comment", "comments",
                "idempotencyKey", "idempotency_key",
                "scopeChanged", "scope_changed",
            }
            if not set(data) <= allowed:
                self._draft_error(400, "bad_gate_decision_request")
                return
            raw_decision = data.get("decision")
            if not isinstance(raw_decision, str) or raw_decision.strip().lower() not in ("approve", "revise", "reject", "escalate"):
                self._draft_error(400, "invalid_gate_decision")
                return
            decision = raw_decision.strip().lower()

            scope_changed = data.get("scopeChanged", data.get("scope_changed", False))
            if not isinstance(scope_changed, bool):
                self._draft_error(400, "bad_gate_decision_request")
                return
            if scope_changed:
                self._draft_error(409, "high_il_reapproval_required")
                return

            raw_idem = data.get("idempotencyKey", data.get("idempotency_key"))
            idem_key: str | None = None
            if raw_idem is not None:
                if not isinstance(raw_idem, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,96}", raw_idem.strip()):
                    self._draft_error(400, "invalid_idempotency_key")
                    return
                idem_key = raw_idem.strip()

            norm_comments: list[str] = []
            single_comment = data.get("comment")
            if single_comment is not None:
                if not isinstance(single_comment, str):
                    self._draft_error(400, "invalid_gate_comment")
                    return
                cleaned = _clean_text_bounded(single_comment, max_chars=400)
                if cleaned:
                    norm_comments.append(cleaned)
            multi_comments = data.get("comments")
            if multi_comments is not None:
                if not isinstance(multi_comments, list) or len(multi_comments) > 16:
                    self._draft_error(400, "invalid_gate_comment")
                    return
                for c in multi_comments:
                    if not isinstance(c, str):
                        self._draft_error(400, "invalid_gate_comment")
                        return
                    cleaned = _clean_text_bounded(c, max_chars=400)
                    if cleaned:
                        norm_comments.append(cleaned)

            req_canon = json.dumps(
                {"taskRef": task_ref, "gateId": gate_id, "decision": decision, "comments": norm_comments},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            req_hash = hashlib.sha256(req_canon.encode("utf-8")).hexdigest()
            now_ts = int(time.time())

            with gate_lock, db_lock, closing(self._open_db()) as conn:
                if project_store.saved_history(conn, task_ref):
                    self._draft_error(409, "historical_task_readonly")
                    return
                if idem_key is not None:
                    prev_row = conn.execute(
                        "SELECT request_hash, response_json FROM workbench_gate_decisions "
                        "WHERE task_ref = ? AND gate_id = ? AND idempotency_key = ?",
                        (task_ref, gate_id, idem_key),
                    ).fetchone()
                    if prev_row is not None:
                        if prev_row[0] != req_hash:
                            self._draft_error(409, "idempotency_conflict")
                            return
                        try:
                            cached_resp = json.loads(prev_row[1])
                            status_code = 409 if cached_resp.get("ok") is False else 200
                            self._draft_json(status_code, cached_resp)
                            return
                        except json.JSONDecodeError:
                            pass

                row = conn.execute(
                    "SELECT status, review_round, max_review_rounds, comments_json FROM workbench_gate_states "
                    "WHERE task_ref = ? AND gate_id = ?",
                    (task_ref, gate_id),
                ).fetchone()
                if row is None:
                    cur_status = "pending"
                    review_round = 0
                    max_rounds = 2
                    stored_comments: list[str] = []
                else:
                    cur_status = str(row[0] or "pending")
                    review_round = int(row[1] or 0)
                    max_rounds = int(row[2] or 2)
                    try:
                        loaded_c = json.loads(row[3] or "[]")
                        stored_comments = [str(x) for x in loaded_c] if isinstance(loaded_c, list) else []
                    except json.JSONDecodeError:
                        stored_comments = []

                merged_comments = (stored_comments + norm_comments)[-24:]
                resp_status = 200
                if decision in ("revise", "reject"):
                    if cur_status == "gate_escalation":
                        new_status = "gate_escalation"
                        resp_status = 409
                        resp_body: dict[str, Any] = {
                            "ok": False,
                            "code": "gate_escalation",
                            "taskRef": task_ref,
                            "gateId": gate_id,
                            "status": "gate_escalation",
                            "reviewRound": review_round,
                            "maxReviewRounds": max_rounds,
                            "comments": merged_comments,
                            "serverEpoch": server_epoch,
                        }
                    else:
                        next_round = review_round + 1
                        if next_round > max_rounds:
                            new_status = "gate_escalation"
                            review_round = next_round
                            resp_status = 409
                            resp_body = {
                                "ok": False,
                                "code": "gate_escalation",
                                "taskRef": task_ref,
                                "gateId": gate_id,
                                "status": "gate_escalation",
                                "reviewRound": review_round,
                                "maxReviewRounds": max_rounds,
                                "comments": merged_comments,
                                "serverEpoch": server_epoch,
                            }
                        else:
                            new_status = "revising"
                            review_round = next_round
                            resp_body = {
                                "ok": True,
                                "taskRef": task_ref,
                                "gateId": gate_id,
                                "decision": decision,
                                "status": new_status,
                                "reviewRound": review_round,
                                "maxReviewRounds": max_rounds,
                                "comments": merged_comments,
                                "serverEpoch": server_epoch,
                            }
                elif decision == "approve":
                    if cur_status == "gate_escalation":
                        new_status = "gate_escalation"
                        resp_status = 409
                        resp_body = {
                            "ok": False,
                            "code": "gate_escalation",
                            "taskRef": task_ref,
                            "gateId": gate_id,
                            "status": "gate_escalation",
                            "reviewRound": review_round,
                            "maxReviewRounds": max_rounds,
                            "comments": merged_comments,
                            "serverEpoch": server_epoch,
                        }
                    else:
                        new_status = "approved"
                        resp_body = {
                            "ok": True,
                            "taskRef": task_ref,
                            "gateId": gate_id,
                            "decision": decision,
                            "status": new_status,
                            "reviewRound": review_round,
                            "maxReviewRounds": max_rounds,
                            "comments": merged_comments,
                            "serverEpoch": server_epoch,
                        }
                else:
                    new_status = "gate_escalation"
                    resp_body = {
                        "ok": True,
                        "taskRef": task_ref,
                        "gateId": gate_id,
                        "decision": decision,
                        "status": new_status,
                        "reviewRound": review_round,
                        "maxReviewRounds": max_rounds,
                        "comments": merged_comments,
                        "serverEpoch": server_epoch,
                    }

                conn.execute(
                    "INSERT INTO workbench_gate_states (task_ref, gate_id, status, review_round, max_review_rounds, comments_json, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(task_ref, gate_id) DO UPDATE SET status=excluded.status, review_round=excluded.review_round, "
                    "max_review_rounds=excluded.max_review_rounds, comments_json=excluded.comments_json, updated_at=excluded.updated_at",
                    (task_ref, gate_id, new_status, review_round, max_rounds, json.dumps(merged_comments, ensure_ascii=False), now_ts),
                )
                if idem_key is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO workbench_gate_decisions (task_ref, gate_id, idempotency_key, request_hash, response_json, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (task_ref, gate_id, idem_key, req_hash, json.dumps(resp_body, ensure_ascii=False), now_ts),
                    )
                conn.commit()
            self._draft_json(resp_status, resp_body)

        def _normalize_conclusion_item(self, raw: Mapping[str, Any]) -> dict[str, Any] | None:
            role_raw = str(raw.get("role") or raw.get("roleId") or raw.get("senderRole") or "").strip().lower()
            if role_raw not in EXTENDED_SHARED_ROLE_NAMES:
                return None
            receipt_id = _clean_text_bounded(str(raw.get("receiptId") or raw.get("receipt_id") or "").strip(), max_chars=96)
            seq_val = raw.get("seq")
            seq_int = int(seq_val) if isinstance(seq_val, int) and not isinstance(seq_val, bool) else 0

            summary_raw = str(raw.get("summary") or raw.get("conclusion") or raw.get("text") or raw.get("body") or "")
            summary = _clean_text_bounded(summary_raw, max_chars=800)

            raw_files = raw.get("files") if isinstance(raw.get("files"), list) else []
            files: list[str] = []
            for f in raw_files[:20]:
                fpath = f.get("path") if isinstance(f, Mapping) else f
                if isinstance(fpath, str) and _is_safe_project_rel_path(fpath):
                    cleaned_p = readable_diff.redact_secrets_only(fpath.strip())
                    if cleaned_p not in files:
                        files.append(cleaned_p)

            check_raw = str(raw.get("checkText") or raw.get("checkSummary") or raw.get("selfCheck") or "")
            check_text = _clean_text_bounded(check_raw, max_chars=240)
            check_passed_raw = raw.get("checkPassed")
            check_passed = check_passed_raw if isinstance(check_passed_raw, bool) else None

            def _safe_model_str(val: Any) -> str:
                if not isinstance(val, str):
                    return ""
                s = val.strip()
                if not s or s.startswith("-") or not _SAFE_MODEL_ID_RE.fullmatch(s):
                    return ""
                return s if readable_diff.redact_secrets_only(s) == s else ""

            raw_model = raw.get("model") if isinstance(raw.get("model"), Mapping) else {}
            actual_model = _safe_model_str(raw_model.get("id") or raw.get("actualModel") or raw.get("modelId"))
            requested_model = _safe_model_str(raw_model.get("requestedId") or raw.get("requestedModel"))
            req_prov = str(raw_model.get("requestedProvider") or raw.get("requestedProvider") or "").strip() or None
            act_prov = str(raw_model.get("actualProvider") or raw.get("actualProvider") or "").strip() or None
            dg = model_probe.detect_model_downgrade(
                requested_model,
                actual_model,
                requested_provider=req_prov,
                actual_provider=act_prov,
            )
            actual_display = model_probe.display_name_for_model(actual_model) if actual_model else ""
            req_display = model_probe.display_name_for_model(requested_model) if requested_model else ""

            raw_cites = raw.get("citations") if isinstance(raw.get("citations"), list) else []
            citations: list[str] = []
            for c in raw_cites[:8]:
                ctext = c.get("text") or c.get("label") if isinstance(c, Mapping) else c
                if isinstance(ctext, str):
                    cclean = _clean_text_bounded(ctext, max_chars=160)
                    if cclean:
                        citations.append(cclean)

            ts_val = _clean_text_bounded(str(raw.get("ts") or raw.get("createdAt") or raw.get("created_at") or "").strip(), max_chars=64)
            return {
                "receiptId": receipt_id,
                "role": role_raw,
                "summary": summary or "已完成改动并交回结果",
                "files": files,
                "checkText": check_text,
                "checkPassed": check_passed,
                "model": {
                    "id": actual_model,
                    "displayName": actual_display,
                    "requestedId": requested_model,
                    "requestedDisplayName": req_display,
                    "downgraded": bool(dg["downgraded"]),
                    "status": str(dg["status"]),
                },
                "citations": citations,
                "ts": ts_val,
                "seq": seq_int,
            }

        def _task_conclusions_get(self, raw_task_ref: str, query: str) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            try:
                task_ref = _canonical_task_ref(_task_id_candidates(_safe_task_ref_segment(raw_task_ref))[0])
                params = self._parse_query(query, max_fields=3)
                if not set(params) <= {"sinceSeq", "since_seq", "project_id"}:
                    raise ValueError("unexpected_query_param")
                since_raw = (params.get("sinceSeq") or params.get("since_seq") or "0").strip()
                if not re.fullmatch(r"[0-9]{1,10}", since_raw):
                    raise ValueError("invalid_cursor")
                since_seq = int(since_raw)
                project_id = params.get("project_id") or project_store.DEFAULT_PROJECT_ID
                if not project_store._PROJECT_ID_RE.match(project_id):
                    raise ValueError("invalid_project_id")
            except ValueError as exc:
                self._draft_error(400, str(exc) or "bad_request")
                return

            raw_items: list[Mapping[str, Any]] = []
            if callable(conclusions_provider):
                try:
                    provided = _call_with_supported_kwargs(
                        conclusions_provider,
                        task_ref=task_ref,
                        since_seq=since_seq,
                        project_id=project_id,
                    )
                    if isinstance(provided, Mapping) and isinstance(provided.get("conclusions"), list):
                        raw_items = [x for x in provided["conclusions"] if isinstance(x, Mapping)]
                    elif isinstance(provided, list):
                        raw_items = [x for x in provided if isinstance(x, Mapping)]
                except (OSError, ValueError, RuntimeError):
                    self._draft_error(503, "conclusions_unavailable")
                    return
            else:
                snap_val = None
                if production_blueprints:
                    try:
                        with db_lock, closing(self._open_db()) as conn:
                            active_project = _resolve_effective_task_project(conn, task_ref, project_id)
                            if active_project != project_id:
                                self._draft_error(404, "conclusions_not_found")
                                return
                        response = draft_call("task_conclusions_summary", project_id=project_id,
                                              task_ref=task_ref, since_seq=since_seq)
                        if not isinstance(response, Mapping) or response.get("ok") is not True:
                            missing = isinstance(response, Mapping) and response.get("code") == "conclusions_not_found"
                            self._draft_error(404 if missing else 503,
                                              "conclusions_not_found" if missing else "conclusions_unavailable")
                            return
                        raw_items = response["conclusions"]
                        if not isinstance(raw_items, list) or not all(isinstance(row, Mapping) for row in raw_items):
                            raise ValueError("conclusions_unavailable")
                    except (KeyError, TypeError, OSError, sqlite3.Error, ValueError, RuntimeError):
                        self._draft_error(503, "conclusions_unavailable")
                        return
                else:
                    snap_val, _, _ = self._snapshot()
                snap_task = snap_val.get("task") if isinstance(snap_val, Mapping) and isinstance(snap_val.get("task"), Mapping) else {}
                if str(snap_task.get("id") or "") == task_ref:
                    for ag in snap_val.get("agents") or ():
                        if not isinstance(ag, Mapping):
                            continue
                        aid = str(ag.get("id") or "").strip().lower()
                        if aid not in SHARED_ROLE_NAMES:
                            continue
                        receipts = [r for r in (ag.get("receipts") or ()) if isinstance(r, Mapping)]
                        last_r = receipts[-1] if receipts else {}
                        act = ag.get("activity") if isinstance(ag.get("activity"), Mapping) else {}
                        summary_str = str(last_r.get("summary") or act.get("note") or ag.get("summary") or "").strip()
                        if not receipts and not summary_str:
                            continue
                        rid = str(last_r.get("receiptId") or last_r.get("publicRef") or last_r.get("id") or f"snap-{task_ref}-{aid}")
                        raw_items.append({
                            "receiptId": rid,
                            "role": aid,
                            "summary": summary_str or "已完成本阶段交回",
                            "files": list(ag.get("files") or last_r.get("files") or ()),
                            "checkText": str(last_r.get("checkText") or ag.get("checkText") or ""),
                            "checkPassed": last_r.get("checkPassed") if "checkPassed" in last_r else ag.get("checkPassed"),
                            "actualModel": str(ag.get("actualModel") or last_r.get("actualModel") or ""),
                            "requestedModel": str(ag.get("requestedModel") or last_r.get("requestedModel") or ""),
                            "citations": list(ag.get("citations") or last_r.get("citations") or ()),
                            "ts": str(last_r.get("ts") or act.get("updatedAt") or ""),
                        })
                gate_states: dict[str, Any] = {}
                try:
                    with db_lock, closing(self._open_db()) as conn:
                        msgs = ([] if production_blueprints else
                                project_store.list_messages(conn, project_id, task_id=task_ref, since_id=0, limit=100))
                        gate_rows = conn.execute(
                            "SELECT gate_id, status, review_round, max_review_rounds, comments_json "
                            "FROM workbench_gate_states WHERE task_ref = ?",
                            (task_ref,),
                        ).fetchall()
                        for grow in gate_rows:
                            try:
                                gcomments = json.loads(grow[4] or "[]")
                            except json.JSONDecodeError:
                                gcomments = []
                            gate_states[str(grow[0])] = {
                                "gateId": str(grow[0]),
                                "status": str(grow[1]),
                                "reviewRound": int(grow[2] or 0),
                                "maxReviewRounds": int(grow[3] or 2),
                                "comments": gcomments if isinstance(gcomments, list) else [],
                            }
                except (OSError, sqlite3.Error, ValueError):
                    msgs = []
                for msg in msgs:
                    if not isinstance(msg, Mapping):
                        continue
                    msg_sender = str(msg.get("senderRole") or msg.get("sender_role") or "").strip().lower()
                    kind = str(msg.get("kind") or "").strip().lower()
                    if msg_sender == "user" or kind in ("user_followup", "user"):
                        continue
                    meta = msg.get("meta") if isinstance(msg.get("meta"), Mapping) else {}
                    rid = str(meta.get("receiptId") or "").strip()
                    if not rid and kind not in ("agent_conclusion", "conclusion", "role_return"):
                        continue
                    raw_items.append({
                        "receiptId": rid or f"msg-{msg.get('id')}",
                        "role": msg.get("senderRole") or msg.get("sender_role") or "",
                        "summary": msg.get("body") or msg.get("text") or "",
                        "files": meta.get("files") if isinstance(meta.get("files"), list) else [],
                        "checkText": meta.get("checkText") or "",
                        "checkPassed": meta.get("checkPassed"),
                        "actualModel": meta.get("actualModel") or "",
                        "requestedModel": meta.get("requestedModel") or "",
                        "citations": meta.get("citations") if isinstance(meta.get("citations"), list) else [],
                        "ts": msg.get("createdAt") or "",
                        "seq": int(msg.get("id") or 0),
                    })

            deduped: dict[str, dict[str, Any]] = {}
            ordered: list[dict[str, Any]] = []
            for raw_item in raw_items:
                norm = self._normalize_conclusion_item(raw_item)
                if norm is None:
                    continue
                if since_seq > 0 and norm["seq"] and norm["seq"] <= since_seq:
                    continue
                rid = norm["receiptId"]
                if rid and rid in deduped:
                    prev = deduped[rid]
                    if norm["summary"] != "已完成改动并交回结果" and len(norm["summary"]) > len(prev["summary"]):
                        prev["summary"] = norm["summary"]
                    if norm["files"] and not prev["files"]:
                        prev["files"] = norm["files"]
                    if norm["checkText"] and not prev["checkText"]:
                        prev["checkText"] = norm["checkText"]
                        prev["checkPassed"] = norm["checkPassed"]
                    if norm["model"]["id"] and not prev["model"]["id"]:
                        prev["model"] = norm["model"]
                    if norm["citations"] and not prev["citations"]:
                        prev["citations"] = norm["citations"]
                    continue
                if rid:
                    deduped[rid] = norm
                ordered.append(norm)

            self._draft_json(200, {
                "ok": True,
                "taskRef": task_ref,
                "conclusions": ordered,
                "gateStates": gate_states if not callable(conclusions_provider) else {},
                "serverEpoch": server_epoch,
            })

        def _models_get(self) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            data = self._get_models_snapshot()
            self._draft_json(200, {
                "ok": True,
                **data,
                "serverEpoch": server_epoch,
            })

        def _models_default_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            if set(data) == {"role", "modelId"} and isinstance(data["modelId"], str):
                raw_mid, effort = data["modelId"], None
            elif set(data) == {"role", "model", "effort"} and (data["model"] is None or isinstance(data["model"], str)):
                raw_mid, effort = data["model"], data["effort"]
            else:
                self._draft_error(400, "bad_model_override")
                return
            raw_role = data.get("role")
            if not isinstance(raw_role, str):
                self._draft_error(400, "bad_model_override")
                return
            role = raw_role.strip().lower()
            if role not in ops_engine.EXTENDED_HOSTS:
                self._draft_error(400, "bad_role")
                return
            model_id = (raw_mid or "").strip()
            if not model_id and effort is not None:
                self._draft_error(400, "bad_effort_override")
                return
            models_snap = self._get_models_snapshot()
            role_entry = (models_snap.get("roles") or {}).get(role) or {}
            if (not (role == "zcode" and not model_id)
                    and not model_probe.supports_model_selection(role, role_entry, model_id, effort)):
                self._draft_error(409, "model_override_not_supported")
                return
            avail = role_entry.get("availableModels") or []
            if model_id:
                if not avail or role_entry.get("stale"):
                    self._draft_error(400, "bad_model_override")
                    return
                try:
                    model_id = model_probe.validate_model_override(model_id, allowed_models=avail)
                except ValueError:
                    self._draft_error(400, "bad_model_override")
                    return
            if effort is not None:
                entry = model_probe._model_entry(avail, model_id)
                try:
                    if role not in model_probe.ROLE_EFFORT_OVERRIDES:
                        raise ValueError("bad_effort_override")
                    supported = model_probe.selection_efforts(role, model_id, entry.get("supportedEfforts", ()),
                                                               locked=entry.get("effortLocked"))
                    effort = model_probe.validate_effort_override(effort, supported_efforts=supported)
                except ValueError:
                    self._draft_error(400, "bad_effort_override")
                    return
            now_ts = int(time.time())
            with db_lock, closing(self._open_db()) as conn:
                if model_id:
                    conn.execute(
                        "INSERT INTO workbench_role_models (role, model_id, effort, updated_at) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(role) DO UPDATE SET model_id=excluded.model_id, effort=excluded.effort, updated_at=excluded.updated_at",
                        (role, model_id, effort, now_ts),
                    )
                else:
                    conn.execute("DELETE FROM workbench_role_models WHERE role = ?", (role,))
                conn.commit()
                _synchronize_user_profile(conn)
            updated = self._get_models_snapshot()
            self._draft_json(200, {
                "ok": True,
                "role": role,
                "modelId": model_id,
                "selectedEffort": (updated.get("roles") or {}).get(role, {}).get("selectedEffort"),
                "roles": updated.get("roles") or {},
                "serverEpoch": server_epoch,
            })

        def _quota_pools_get(self) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            try:
                data = self._get_quota_pools_snapshot(
                    force_refresh=False, **({"wait_renewal_sec": 6} if self._cli_request else {}),
                )
            except (OSError, ValueError, RuntimeError):
                self._draft_error(503, "quota_pools_unavailable")
                return
            self._draft_json(200, {
                "ok": True,
                "updatedAt": data.get("syncedAt", ""),
                **data,
                "serverEpoch": server_epoch,
            })

        def _quota_pools_refresh_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            if not set(data) <= {"roles", "force"}:
                self._draft_error(400, "bad_quota_refresh_request")
                return
            roles = data.get("roles")
            if roles is not None and (not isinstance(roles, list) or
                                      any(not isinstance(role, str) for role in roles)):
                self._draft_error(400, "bad_quota_refresh_request")
                return
            try:
                snap = self._get_quota_pools_snapshot(
                    force_refresh=True, auto_renew=not roles or "kimicode" in roles,
                    **({"wait_renewal_sec": 6} if self._cli_request else {}),
                )
            except (OSError, ValueError, RuntimeError):
                self._draft_error(503, "quota_pools_unavailable")
                return
            self._draft_json(200, {
                "ok": True,
                "updatedAt": snap.get("syncedAt", ""),
                **snap,
                "serverEpoch": server_epoch,
            })

        def _client_disconnected(self) -> bool:
            if sse_stop.is_set():
                return True
            try:
                sock = self.connection
                readable, _, errored = select.select([sock], [], [sock], 0)
                if errored:
                    return True
                if readable:
                    peeked = sock.recv(1, socket.MSG_PEEK)
                    if peeked == b"":
                        return True
            except (OSError, ValueError, AttributeError, TypeError):
                return True
            return False

        def _events_get(self, query: str) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            try:
                params = self._parse_query(query, max_fields=6)
                if not set(params) <= {"since", "project_id", "task_id", "limit", "stream"}:
                    raise ValueError("unexpected_query_param")
                since_raw = params.get("since", "0")
                limit_raw = params.get("limit", "200")
                if not re.fullmatch(r"[0-9]{1,10}", since_raw) or not re.fullmatch(r"[0-9]{1,4}", limit_raw):
                    raise ValueError("invalid_cursor_or_limit")
                since_seq = int(since_raw)
                limit = int(limit_raw)
                project_id = params.get("project_id") or None
                task_id = params.get("task_id") or None
                stream_param = params.get("stream", "").strip().lower()
                if stream_param not in ("", "0", "1", "true", "false"):
                    raise ValueError("invalid_stream_param")
                if self._cli_request and (stream_param != "1" or not project_id or task_id):
                    self._draft_error(403, "cli_access_denied")
                    return
                accept = (self.headers.get("Accept") or "").lower()
                sse_mode = ("text/event-stream" in accept) or (stream_param in ("1", "true"))
                snap_val, _, _ = self._snapshot()
                _project_protected_snapshot_events(snap_val)
                info = bus.replay_info(since_seq, project_id=project_id, task_id=task_id, limit=limit)
            except ValueError as exc:
                self._draft_error(400, str(exc) or "bad_events_query")
                return

            if not sse_mode:
                events = info["events"]
                cursor = events[-1]["seq"] if events else max(since_seq, info["latest_seq"])
                self._draft_json(200, {
                    "ok": True,
                    "events": events,
                    "cursor": cursor,
                    "fellBehind": info["fell_behind"],
                    "latestSeq": info["latest_seq"],
                    "discussionStates": _snapshot_disc_states(project_id=project_id, task_id=task_id),
                    "serverEpoch": server_epoch,
                })
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            if shared:
                self.send_header("Content-Security-Policy", WORKBENCH_CSP if draft_call is not None else SHARED_CSP)
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            cursor = since_seq
            try:
                epoch_payload = json.dumps({"serverEpoch": server_epoch}, ensure_ascii=True, separators=(",", ":"))
                self.wfile.write(f"event: server_epoch\ndata: {epoch_payload}\n\n".encode("ascii"))
                disc_states = _snapshot_disc_states(project_id=project_id, task_id=task_id)
                if disc_states:
                    payload = json.dumps(disc_states, ensure_ascii=True, separators=(",", ":"))
                    self.wfile.write(f"event: discussion_states\ndata: {payload}\n\n".encode("ascii"))
                for ev in info["events"]:
                    self.wfile.write(chat_events.format_sse(ev).encode("utf-8"))
                    cursor = max(cursor, int(ev["seq"]))
                self.wfile.write(chat_events.format_sse_heartbeat().encode("utf-8"))
                self.wfile.flush()
                last_beat = time.monotonic()
                hb_interval = max(0.05, float(sse_heartbeat_sec))
                while not self._client_disconnected():
                    with bus_cond:
                        bus_cond.wait(timeout=0.15)
                    if self._client_disconnected():
                        break
                    pending = bus.since(cursor, project_id=project_id, task_id=task_id, limit=limit)
                    wrote = False
                    for ev in pending:
                        self.wfile.write(chat_events.format_sse(ev).encode("utf-8"))
                        cursor = max(cursor, int(ev["seq"]))
                        wrote = True
                    now = time.monotonic()
                    if now - last_beat >= hb_interval:
                        self.wfile.write(chat_events.format_sse_heartbeat().encode("utf-8"))
                        last_beat = now
                        wrote = True
                    if wrote:
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
                return

        def _read_idempotency_key(self, data: dict[str, Any] | None = None, *, prefix: str) -> str | None:
            hdrs = self.headers.get_all("Idempotency-Key") or []
            if len(hdrs) > 1:
                self._draft_error(400, "invalid_idempotency_key")
                return None
            if hdrs:
                cleaned = hdrs[0].strip()
                if not re.fullmatch(r"[A-Za-z0-9._:-]{4,128}", cleaned):
                    self._draft_error(400, "invalid_idempotency_key")
                    return None
                return cleaned
            body_key = data.get("idempotency_key") if isinstance(data, dict) else None
            if body_key is not None:
                if not isinstance(body_key, str):
                    self._draft_error(400, "invalid_idempotency_key")
                    return None
                cleaned = body_key.strip()
                if cleaned:
                    if not re.fullmatch(r"[A-Za-z0-9._:-]{4,128}", cleaned):
                        self._draft_error(400, "invalid_idempotency_key")
                        return None
                    return cleaned
            return f"{prefix}-{uuid.uuid4().hex}"

        def _policy_request_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            allowed = {"policy", "target_policy", "requested_by", "reason"}
            if not set(data) <= allowed:
                self._draft_error(400, "bad_policy_request")
                return
            target = data.get("target_policy", data.get("policy"))
            requested_by = "cli" if self._cli_request else "workbench"
            reason = data.get("reason", "")
            try:
                pending = policy_bridge.queue_policy_change(
                    target,
                    requested_by=requested_by,
                    reason=reason,
                )
            except ValueError as exc:
                self._draft_error(400, str(exc) or "invalid_policy")
                return
            idem = self._read_idempotency_key(prefix="policy")
            if idem is None:
                return
            if shared:
                if draft_call is None:
                    self._draft_error(503, "approval_unavailable")
                    return
                try:
                    coord_res = draft_call(
                        "enqueue_policy_request",
                        policy=pending["target_policy"],
                        requested_by=requested_by,
                        reason=reason,
                        idempotency_key=idem,
                    )
                    if isinstance(coord_res, dict) and coord_res.get("ok") is True:
                        req_state = str(coord_res.get("state") or "pending")
                        applied = req_state == "approved"
                        status_val = "pending_approval" if req_state == "pending" else req_state
                        _track_admin_request(
                            coord_res.get("requestId"),
                            kind="policy",
                            title=f"调整审批策略为「{pending.get('target_label') or pending['target_policy']}」",
                        )
                        self._draft_json(202, {
                            "ok": True,
                            **pending,
                            "applied": applied,
                            "status": status_val,
                            "targetPolicy": pending["target_policy"],
                            "requiresHighIl": True,
                            "requestId": coord_res["requestId"],
                            "state": req_state,
                            "replayed": bool(coord_res.get("replayed")),
                            "source": "coordinator_durable_queue",
                            "hint": policy_bridge.MANUAL_SWITCH_HINT,
                        })
                        return
                    if isinstance(coord_res, dict):
                        code = str(coord_res.get("code") or "")
                        if code == "idempotency_conflict":
                            self._draft_error(409, "idempotency_conflict")
                            return
                        if code in ("approval_bad_request", "approval_policy_invalid", "invalid_policy"):
                            self._draft_error(400, code)
                            return
                        if "denied" in code:
                            self._draft_error(403, code)
                            return
                except (OSError, ValueError, RuntimeError, TypeError):
                    pass
                self._draft_error(503, "approval_unavailable")
                return
            with policy_lock:
                pending_policies.append(pending)
                if len(pending_policies) > 20:
                    del pending_policies[:-20]
            self._draft_json(202, {
                "ok": True,
                **pending,
                "source": "local_preview_manual_high_il_only",
                "hint": policy_bridge.MANUAL_SWITCH_HINT,
            })

        def _approvals_history_get(self, query: str) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "draft_origin_denied")
                return
            from urllib.parse import parse_qs

            params = parse_qs(query, keep_blank_values=False)
            raw_limit = (params.get("limit") or ["30"])[0]
            try:
                limit = int(raw_limit)
            except ValueError:
                self._draft_error(400, "bad_history_query")
                return
            limit = max(1, min(50, limit))
            outcome = ((params.get("outcome") or ["all"])[0] or "all").strip().lower()
            project_id = ((params.get("project_id") or [project_store.DEFAULT_PROJECT_ID])[0] or project_store.DEFAULT_PROJECT_ID).strip()
            if not project_store._PROJECT_ID_RE.fullmatch(project_id) or outcome not in ("all", "queued", "approved", "used", "rejected", "stale", "expired"):
                self._draft_error(400, "bad_history_query")
                return
            try:
                arguments = {"limit": limit, "outcome": outcome, "project_id": project_id}
                if self._cli_request and "task_ref" in params:
                    refs = params["task_ref"]
                    if len(refs) != 1 or not re.fullmatch(r"TASK-[0-9A-F]{8}|start-[0-9a-f]{32}|adminreq-[0-9a-f]{32}", refs[0]):
                        self._draft_error(400, "bad_history_query")
                        return
                    arguments["task_ref"] = refs[0]
                result = draft_call("approval_history_summary", **arguments)
            except (OSError, ValueError, RuntimeError):
                self._draft_error(503, "approval_history_unavailable")
                return
            if not isinstance(result, dict) or result.get("ok") is not True:
                code = str((result or {}).get("code") or "approval_history_unavailable")
                self._draft_error(403 if "denied" in code else 503, code)
                return
            self._draft_json(200, {
                "ok": True,
                "items": result.get("items", []),
                "total": int(result.get("total", 0)),
                "truncated": bool(result.get("truncated", False)),
            })

        def _enqueue_admin_post(self, op: str, *, payload: dict[str, Any]) -> None:
            if not shared or draft_call is None:
                self._draft_error(503, "draft_unavailable")
                return
            try:
                result = draft_call(op, **payload)
            except (OSError, ValueError, RuntimeError):
                self._draft_error(503, "draft_unavailable")
                return
            if not isinstance(result, dict) or result.get("ok") is not True:
                code = str((result or {}).get("code") or "admin_enqueue_rejected")
                status = 409 if code in ("idempotency_conflict", "rebind_in_progress", "rebind_write_locked", "rebind_active_attempt", "target_binding_required", "target_binding_expired", "target_binding_unverified") else 400 if code in ("bad_role", "rebind_bad_request", "approval_bad_request", "bad_task_draft") else 403 if "denied" in code else 503
                self._draft_error(status, code)
                return
            admin_kind = "switch_lead" if op == "enqueue_controller_switch" else "rebind_session" if op == "enqueue_rebind_request" else op
            admin_title = (
                f"切换总负责为 {payload.get('target_role', '')}"
                if admin_kind == "switch_lead"
                else f"重新绑定 {payload.get('role', '')} 会话"
                if admin_kind == "rebind_session"
                else admin_kind
            )
            _track_admin_request(
                result.get("requestId"),
                kind=admin_kind,
                title=admin_title,
                project_id=str(payload.get("project_id") or ""),
            )
            self._draft_json(202, {
                "ok": True,
                "requestId": result["requestId"],
                "state": result.get("state", "pending"),
                "replayed": bool(result.get("replayed")),
                "requiresHighIl": True,
            })

        def _lead_controller_request_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            allowed = {"target_role", "project_id", "idempotency_key"}
            if not set(data) <= allowed or not isinstance(data.get("target_role"), str):
                self._draft_error(400, "bad_role")
                return
            project_raw = data.get("project_id")
            if project_raw is not None and not isinstance(project_raw, str):
                self._draft_error(400, "approval_bad_request")
                return
            idem = self._read_idempotency_key(data, prefix="ctrl")
            if idem is None:
                return
            self._enqueue_admin_post(
                "enqueue_controller_switch",
                payload={
                    "target_role": data["target_role"].strip().lower(),
                    "project_id": (project_raw or "").strip() or project_store.DEFAULT_PROJECT_ID,
                    "idempotency_key": idem,
                },
            )

        def _sessions_rebind_request_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            allowed = {"role", "target_id", "project_id", "idempotency_key"}
            if not set(data) <= allowed or not isinstance(data.get("role"), str):
                self._draft_error(400, "rebind_bad_request")
                return
            idem = (self.headers.get("Idempotency-Key") or data.get("idempotency_key") or "").strip() or f"rebindreq-{uuid.uuid4().hex}"
            payload: dict[str, Any] = {
                "role": data["role"].strip().lower(),
                "project_id": data.get("project_id") or project_store.DEFAULT_PROJECT_ID,
                "idempotency_key": idem,
            }
            if data.get("target_id") is not None:
                payload["target_id"] = data["target_id"]
            self._enqueue_admin_post("enqueue_rebind_request", payload=payload)

        def _runtime_capabilities(self, snapshot: dict[str, Any] | None, *, online: bool) -> dict[str, Any]:
            policy_connected = online and shared and callable(draft_call)
            reg_win = self._resolve_registered_window()
            quotas = self._live_quotas(snapshot)
            return {
                "readableDiff": {
                    "wired": bool(readable_diff_fn is not None or diff_repo_resolver is not None),
                    "source": (
                        "resolver" if diff_repo_resolver is not None
                        else ("callback" if readable_diff_fn is not None else "unwired_medium_il_readonly")
                    ),
                },
                "approvalFocus": {
                    "wired": reg_win is not None,
                    "source": "protected_registration" if reg_win is not None else "manual_switch_only",
                },
                "policyChange": {
                    "wiredToCoordinator": policy_connected,
                    "applied": False,
                    "source": ("coordinator_durable_queue" if policy_connected
                               else ("unavailable" if shared else "local_preview_manual_high_il_only")),
                },
                "reviewCommittee": {
                    "wired": True,
                    "source": "custom_runner" if callable(review_runner_fn) else "snapshot_state_rules",
                    "readOnly": True,
                },
                "declarativeVerifyHooks": {
                    "wiredToProduction": True,
                    "isolatedFromCoordinator": True,
                    "scope": "headless_cli_only",
                    "nativeTrack": "legacy_hooks_only",
                    "executionTier": "medium_il_headless_runner",
                    "coordinatorBaseShaVerified": True,
                    "attestation": "authorized_medium_il_runner_bound",
                },
                "nativeVerifyHooks": {
                    "wired": False,
                    "isolatedIdentity": "TeamUpVerifier",
                    "executionTier": "appcontainer_no_capabilities",
                    "toolset": "bundled_python",
                    "coverage": "unverified",
                },
                "usageTelemetry": {
                    "wired": True,
                    "storage": "workbench_sqlite",
                },
                "quotaTelemetry": {
                    "wired": bool(quotas),
                    "source": (
                        "cc_switch_sqlite" if (
                            callable(quotas_provider)
                            and isinstance(quotas, dict)
                            and any(isinstance(v, dict) and v.get("source") == "cc_switch_sqlite" for v in quotas.values())
                        ) else (
                            "custom_provider" if callable(quotas_provider)
                            else ("protected_snapshot" if quotas else "unavailable")
                        )
                    ),
                },
                "providerSwitch": {
                    "wired": True,
                    "requiresHighIl": True,
                    "pendingCount": len(switch_queue.list_items(status="pending_approval")),
                    "source": "cc_switch_high_il_queue",
                },
                "notifySinks": {
                    "wiredToProduction": False,
                },
                "leadDiscuss": {
                    "wired": True,
                    "localCliEnabled": bool(enable_local_lead_cli),
                    "pinnedCliReady": bool(_resolve_lead_cli_pins() if enable_local_lead_cli else False),
                    "sessionReuse": "discussion_scoped_turn1_anchored",
                    "source": (
                        "custom_discusser"
                        if (callable(lead_discusser) or isinstance(lead_discusser, dict))
                        else (
                            "local_cli_with_rules_fallback"
                            if enable_local_lead_cli
                            else "rules_fallback"
                        )
                    ),
                },
                "workerSessionReuse": {
                    "withinLeaseRework": True,
                    "maxReworkTurns": 3,
                    "contextResetThreshold": 0.70,
                    "crossAttemptSchedule": "single_attempt_a1_only",
                },
                "bakeoffSynthesis": {
                    "wired": True,
                    "readOnly": True,
                    "localCliEnabled": bool(enable_local_lead_cli),
                },
            }

        def _resolve_registered_window(self) -> dict[str, Any] | None:
            if callable(registration_provider):
                reg = registration_provider()
                return reg if isinstance(reg, dict) else None
            if shared_config_dir is not None:
                reg_path = Path(shared_config_dir) / "approval-window.json"
                try:
                    if (reg_path.is_file() and verify_protected_path(reg_path.parent)
                            and verify_protected_path(reg_path)):
                        loaded = json.loads(reg_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            loaded.setdefault("registration_path", str(reg_path))
                            return loaded
                except (OSError, ValueError, TypeError):
                    return None
            return None

        def _approval_focus_post(self, parsed_data: dict[str, Any] | None = None) -> None:
            data = parsed_data if parsed_data is not None else self._read_json_post()
            if data is None:
                return
            # Never trust client-supplied pid/hwnd/registration paths.
            registered_window = self._resolve_registered_window()
            result = policy_bridge.focus_high_il_window(
                title=policy_bridge.WINDOW_TITLE,
                registered_window=registered_window,
            )
            if not isinstance(result, dict) or result.get("ok") is not True:
                reason = str((result or {}).get("reason") or "untrusted_window_identity")
                hint = str((result or {}).get("hint") or policy_bridge.MANUAL_SWITCH_HINT)
                self._draft_json(200, {"ok": False, "reason": reason, "hint": hint})
                return
            self._draft_json(200, {
                "ok": True,
                **{k: result[k] for k in ("hwnd", "pid", "title") if k in result},
            })

        def _reviews_get(self, query: str) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            try:
                params = self._parse_query(query, max_fields=2)
                if not set(params) <= {"task_ref", "task_id"}:
                    raise ValueError("unexpected_query_param")
                task_filter = params.get("task_ref") or params.get("task_id") or None
                if task_filter is not None:
                    task_filter = project_store._validate_task_id(task_filter)
            except ValueError as exc:
                self._draft_error(400, str(exc) or "bad_request")
                return
            with reviews_lock:
                items = [
                    dict(r) for r in stored_reviews
                    if task_filter is None or r.get("taskRef") == task_filter
                ]
            self._draft_json(200, {
                "ok": True,
                "reviews": items,
                "latest": items[-1] if items else None,
            })

        def _reviews_run_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            allowed = {"mode", "reviewers", "project_id", "projectId", "task_ref", "taskRef"}
            if not set(data) <= allowed:
                self._draft_error(400, "bad_review_request")
                return
            mode = data.get("mode", "committee")
            reviewers = data.get("reviewers")
            project_id = data.get("project_id", data.get("projectId"))
            task_ref = data.get("task_ref", data.get("taskRef"))
            if mode not in ("advisor", "committee"):
                self._draft_error(400, "invalid_review_mode")
                return
            if project_id is not None and (not isinstance(project_id, str) or not project_store._PROJECT_ID_RE.match(project_id)):
                self._draft_error(400, "invalid_project_id")
                return
            if task_ref is not None:
                try:
                    task_ref = project_store._validate_task_id(task_ref)
                except ValueError:
                    self._draft_error(400, "invalid_task_id")
                    return
            if reviewers is not None:
                if isinstance(reviewers, str):
                    if reviewers not in SHARED_ROLE_NAMES:
                        self._draft_error(400, "invalid_reviewer_role")
                        return
                elif isinstance(reviewers, list) and all(isinstance(r, str) and r in SHARED_ROLE_NAMES for r in reviewers):
                    pass
                else:
                    self._draft_error(400, "invalid_reviewers")
                    return
            verified = self._require_live_snapshot_task(project_id=project_id, task_ref=task_ref)
            if verified is None:
                return
            snapshot, _, trusted_project_id = verified
            snap_for_review = dict(snapshot)
            snap_for_review["projectId"] = trusted_project_id

            def _emit_to_bus(ev: dict[str, Any]) -> None:
                _publish_event(
                    project_id=ev["projectId"],
                    task_id=ev["taskId"],
                    sender_role=ev["senderRole"],
                    kind=ev["kind"],
                    text=ev["text"],
                    meta=ev.get("meta"),
                    event_id=ev.get("id"),
                    ts=ev.get("ts"),
                )

            try:
                result = review_runner.run_review(
                    snap_for_review,
                    mode=mode,
                    reviewers=reviewers,
                    runner=review_runner_fn,
                    emit_event=_emit_to_bus,
                )
            except (ValueError, TypeError, review_runner.ReviewIsolationError) as exc:
                self._draft_error(409, str(exc) or "review_unavailable")
                return
            review_source = "custom_runner" if callable(review_runner_fn) else "snapshot_state_rules"
            advisory_only = bool(result.get("advisoryOnly", not callable(review_runner_fn)))
            independent_review = bool(result.get("independentReview", callable(review_runner_fn)))
            record = {
                **result,
                "reviewSource": review_source,
                "advisoryOnly": advisory_only,
                "independentReview": independent_review,
                "recordedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            with reviews_lock:
                stored_reviews.append(record)
                if len(stored_reviews) > 20:
                    del stored_reviews[:-20]
            _record_backend_telemetry(
                category="review",
                action="run",
                project_id=trusted_project_id,
                task_id=str(result.get("taskRef") or ""),
                mode=mode,
                outcome="ok",
                meta={"verdict": str(result.get("verdict") or "")},
            )
            self._draft_json(200, {
                "ok": True,
                "review": record,
                "reviewSource": review_source,
                "advisoryOnly": advisory_only,
                "independentReview": independent_review,
            })

        def _telemetry_event_post(self) -> None:
            data = self._read_json_post(max_bytes=MAX_TELEMETRY_EVENT_BYTES)
            if data is None:
                return
            allowed = {
                "session_id", "sessionId",
                "project_id", "projectId",
                "task_id", "taskId",
                "category", "action",
                "role", "mode",
                "outcome", "reason_code", "reasonCode",
                "duration_ms", "durationMs",
                "meta",
            }
            if not set(data) <= allowed:
                self._draft_error(400, "bad_telemetry_event")
                return
            if "category" not in data or "action" not in data:
                self._draft_error(400, "bad_telemetry_event")
                return
            try:
                with db_lock, closing(self._open_db()) as conn:
                    row_id = usage_telemetry.record_event(
                        conn,
                        category=str(data.get("category") or ""),
                        action=str(data.get("action") or ""),
                        session_id=data.get("session_id", data.get("sessionId", "")),
                        project_id=data.get("project_id", data.get("projectId", project_store.DEFAULT_PROJECT_ID)),
                        task_id=data.get("task_id", data.get("taskId", "")),
                        role=data.get("role", ""),
                        mode=data.get("mode", ""),
                        outcome=data.get("outcome", "ok"),
                        reason_code=data.get("reason_code", data.get("reasonCode", "")),
                        duration_ms=data.get("duration_ms", data.get("durationMs", 0)),
                        meta=data.get("meta"),
                        source="browser_ui",
                        strict=True,
                    )
                    conn.commit()
            except ValueError as exc:
                self._draft_error(400, str(exc) or "bad_telemetry_event")
                return
            except sqlite3.Error:
                self._draft_error(503, "telemetry_storage_unavailable")
                return
            self._draft_json(202, {"ok": True, "id": row_id})

        def _parse_telemetry_window(self, query: str) -> int | None:
            try:
                params = self._parse_query(query, max_fields=2)
                if not set(params) <= {"window_hours"}:
                    raise ValueError("unexpected_query_param")
                raw_hours = params.get("window_hours", "168").strip()
                if not re.fullmatch(r"[0-9]{1,4}", raw_hours):
                    raise ValueError("invalid_window_hours")
                hours = int(raw_hours)
                if not 1 <= hours <= 2160:
                    raise ValueError("invalid_window_hours")
                return hours
            except ValueError as exc:
                self._draft_error(400, str(exc) or "bad_telemetry_query")
                return None

        def _telemetry_summary_get(self, query: str) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            hours = self._parse_telemetry_window(query)
            if hours is None:
                return
            _reconcile_pending_draft_links(force=True)
            if not demo and state is not None:
                snap_now, online_now, _ = self._snapshot()
                if online_now and isinstance(snap_now, dict):
                    _sync_tracked_task_completion_from_snapshot(snap_now)
            with db_lock, closing(self._open_db()) as conn:
                summary = usage_telemetry.analyze_breakpoints(conn, window_hours=hours)
            self._draft_json(200, {"ok": True, "summary": summary})

        def _telemetry_report_get(self, query: str) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            hours = self._parse_telemetry_window(query)
            if hours is None:
                return
            _reconcile_pending_draft_links(force=True)
            if not demo and state is not None:
                snap_now, online_now, _ = self._snapshot()
                if online_now and isinstance(snap_now, dict):
                    _sync_tracked_task_completion_from_snapshot(snap_now)
            with db_lock, closing(self._open_db()) as conn:
                summary = usage_telemetry.analyze_breakpoints(conn, window_hours=hours)
            markdown = usage_telemetry.render_breakpoint_report_md(summary)
            self._draft_json(200, {"ok": True, "markdown": markdown, "summary": summary})

        def _ops_status_get(self) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            snapshot, online, _ = self._snapshot()
            dep_id = deployment_id
            ledger_id = ""
            services_ok = bool(online and snapshot is not None)
            from_ops_provider = False
            host_configs = _host_configs_from_snapshot(snapshot, online=online, mark_unverified=True)
            lock_holders: list[dict[str, Any]] = []
            if isinstance(snapshot, dict):
                source_info = snapshot.get("source")
                if isinstance(source_info, dict) and isinstance(source_info.get("snapshotId"), str):
                    ledger_id = source_info["snapshotId"]
            services_verified = False
            hosts_verified = False
            locks_verified = False
            cli_health: dict[str, Any] = {}
            service_states: dict[str, str] = {}
            if callable(ops_provider):
                provided = ops_provider()
                if isinstance(provided, dict):
                    from_ops_provider = True
                    services_verified = bool(provided.get("services_verified", True))
                    hosts_verified = bool(provided.get("hosts_verified", True))
                    locks_verified = bool(provided.get("locks_verified", True))
                    if isinstance(provided.get("deployment_id"), str) and provided.get("deployment_id"):
                        dep_id = provided["deployment_id"]
                    if isinstance(provided.get("ledger_id"), str) and provided.get("ledger_id"):
                        ledger_id = provided["ledger_id"]
                    if "services_ok" in provided:
                        services_ok = bool(provided["services_ok"])
                    if isinstance(provided.get("host_configs"), dict):
                        host_configs = provided["host_configs"]
                    if isinstance(provided.get("lock_holders"), list):
                        lock_holders = provided["lock_holders"]
                    if isinstance(provided.get("services"), dict):
                        service_states = {str(k): str(v) for k, v in provided["services"].items()}
                    if isinstance(provided.get("cli_health"), dict):
                        cli_health = ops_engine.sanitize_cli_health(provided["cli_health"])
            self_check = ops_engine.host_self_check(host_configs)
            hosts_label = "七端宿主自检" if self_check["summary"]["total"] == 7 else "宿主自检"
            capabilities = self._runtime_capabilities(snapshot, online=online)
            if from_ops_provider:
                coord_st = service_states.get("TeamUpCoordinator")
                signer_st = service_states.get("TeamUpSigner")
                verifier_st = service_states.get("TeamUpVerifier")
                if online and verifier_st == "Running":
                    capabilities["nativeVerifyHooks"].update(wired=True, coverage="service_running")

                svc_default = "verified" if services_ok else "degraded"
                coord_probe = "verified" if coord_st == "Running" else ("degraded" if coord_st else (svc_default if services_verified else "unverified"))
                signer_probe = "verified" if signer_st == "Running" else ("degraded" if signer_st else (svc_default if services_verified else "unverified"))
                verifier_probe = "verified" if verifier_st == "Running" else ("degraded" if (verifier_st and verifier_st != "Missing") else "unverified")
                probes = {
                    "snapshotPipe": {"status": "verified" if (online and snapshot is not None) else "offline", "measured": True, "label": "只读快照通道"},
                    "coordinatorService": {"status": coord_probe, "measured": services_verified, "label": "TeamUpCoordinator 服务", **({"note": coord_st} if coord_st else {})},
                    "signerService": {"status": signer_probe, "measured": services_verified, "label": "TeamUpSigner 服务", **({"note": signer_st} if signer_st else {})},
                    **({"verifierService": {"status": verifier_probe, "measured": bool(verifier_st and verifier_st != "Missing"), "label": "TeamUpVerifier 验证服务", **({"note": verifier_st} if verifier_st else {})}} if verifier_st else {}),
                    "hosts": {"status": "verified" if self_check["summary"]["all_ready"] else "needs_attention", "measured": hosts_verified, "label": hosts_label},
                    "residualWriteLocks": {
                        "status": ("locked" if lock_holders else "clear") if locks_verified else "unverified",
                        "measured": locks_verified,
                        "label": "残留写锁/句柄",
                        **({} if locks_verified else {"note": "Medium IL 看板未执行内核句柄自检，高危操作由 High IL 封存核验"}),
                    },
                }
            else:
                probes = {
                    "snapshotPipe": {
                        "status": "verified" if (online and snapshot is not None) else "offline",
                        "measured": True,
                        "label": "只读快照通道",
                        "note": "仅证明受保护只读快照可读" if (online and snapshot is not None) else "只读快照暂未连接",
                    },
                    "coordinatorService": {
                        "status": "unverified",
                        "measured": False,
                        "label": "TeamUpCoordinator 服务",
                        "note": "未在看板进程中直接查询 SCM 服务状态",
                    },
                    "signerService": {
                        "status": "unverified",
                        "measured": False,
                        "label": "TeamUpSigner 服务",
                        "note": "看板未直接核验签发服务",
                    },
                    "hosts": {
                        "status": "unverified",
                        "measured": False,
                        "label": hosts_label,
                        "note": "仅展示快照绑定视图，未检查本机宿主文件或进程",
                    },
                    "residualWriteLocks": {
                        "status": "unverified",
                        "measured": False,
                        "label": "残留写锁/句柄",
                        "note": "Medium IL 看板未执行内核句柄与进程自检",
                    },
                }
            card = ops_engine.build_ops_status_card(
                deployment_id=dep_id,
                ledger_id=ledger_id,
                services_ok=services_ok,
                host_summary=host_configs,
                lock_holders=lock_holders,
                services_verified=services_verified,
                hosts_verified=hosts_verified,
                locks_verified=locks_verified,
                probes=probes,
            )
            safe_cli_health = ops_engine.sanitize_cli_health(cli_health) if cli_health else {}
            if online and isinstance(snapshot, dict) and any(
                    isinstance(row, dict) and row.get("id") == "dsh" and row.get("sandboxDegraded") is True
                    for row in (snapshot.get("bindingSessions") or ())):
                safe_cli_health.setdefault("roles", {}).setdefault("dsh", {}).update(
                    status="degraded", sandboxDegraded=True, degradedReason="dsh_windows_sandbox_degraded")
                if isinstance(card.get("hosts"), dict) and isinstance(card["hosts"].get("dsh"), dict):
                    card["hosts"]["dsh"] = {
                        **card["hosts"]["dsh"],
                        "status": "degraded",
                        "sandboxDegraded": True,
                        "degradedReason": "dsh_windows_sandbox_degraded",
                    }
            credential_hosts = _read_sanitized_credential_hosts(shared_config_dir)
            card = {
                **card,
                "capabilities": capabilities,
                "credentialHosts": credential_hosts,
                **{key: snapshot[key] for key in ("activeTasks", "runningRoles")
                   if online and isinstance(snapshot, dict) and key in snapshot},
                **({"cliHealth": safe_cli_health} if safe_cli_health else {}),
            }
            if self._cli_request:
                reg = self._resolve_registered_window()
                source = policy_bridge.approval_readiness(reg, shared_config_dir)
                card["approvalReady"] = source != "unverified"
                card["approvalReadinessSource"] = source
                if not demo and state is not None and hasattr(state, "refresh_now"):
                    snap, offline, _ = state.refresh_now()
                    online = not offline
                else:
                    snap, online, _ = self._snapshot()
                if online and isinstance(snap, dict):
                    card.update(approvalPolicy=snap.get("approvalPolicy"),
                                controlRole=(snap.get("pilot") or {}).get("controlRole"))
            self._draft_json(200, {
                "ok": True,
                "statusCard": card,
                "card": card,
                "hosts": card["hosts"],
                "hostSelfCheck": self_check,
                "capabilities": capabilities,
                "credentialHosts": credential_hosts,
            })

        def _ops_rewire_status_get(self) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "draft_origin_denied")
                return
            from trisession import host_rewire

            pub_dir = Path(shared_config_dir) if shared_config_dir else None
            try:
                status = host_rewire.inspect_hosts(Path.home(), public_dir=pub_dir)
            except _LOCAL_PROBE_ERRORS as exc:
                self._draft_json(503, {"ok": False, "code": "rewire_status_unavailable", "error": ops_engine._redact_text(str(exc))})
                return
            self._draft_json(200, {"ok": True, **status})

        def _ops_upgrade_status_get(self) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "draft_origin_denied")
                return
            from trisession import upgrade_engine

            try:
                status = upgrade_engine.read_upgrade_status()
            except _LOCAL_PROBE_ERRORS as exc:
                self._draft_json(503, {"ok": False, "code": "upgrade_status_unavailable", "error": ops_engine._redact_text(str(exc))})
                return
            self._draft_json(200, {"ok": True, **status})

        def _ops_tray_focus_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            action = str(data.get("action") or "focus_approval").strip()
            if action not in ("focus_approval", "open_workbench", "status"):
                self._draft_error(400, "bad_tray_focus_request")
                return
            if action == "focus_approval":
                self._approval_focus_post(parsed_data=data)
                return
            self._draft_json(200, {"ok": True, "action": action})

        def _start_managed_kimi_login(self, region: str, mode: str, *, auto=False, force_on_401=False,
                                      expected_digest=None):
            with login_lock:
                if auto and time.monotonic() < kimi_confirmation.get("expires", 0.0):
                    return {"state": "failed", "errorCode": "credential_confirmation_required"}
                if kimi_login.get("state") in ("active", "refreshing"):
                    if (region, mode) != (kimi_login["region"], kimi_login["mode"]):
                        return {"state": "failed", "errorCode": "credential_dialog_busy"}
                    keys = ("loginReceipt", "role", "poolId", "mode", "region", "pollExpiresAt")
                    return {"state": "active", **{key: kimi_login[key] for key in keys}}
                if auto and kimi_login.get("state") == "failed" and time.monotonic() < kimi_login["ended"] + 60:
                    return {"state": "failed", "errorCode": kimi_login["errorCode"]}
                if not shared_config_dir:
                    return {"state": "failed", "errorCode": "credential_dialog_unavailable"}
                receipt = "login-" + secrets.token_hex(12)
                capture = _LoginCapture()
                initial = {"state": "active", "loginReceipt": receipt, "role": "kimicode",
                           "poolId": kimi_renewal.POOL_ID, "mode": mode, "region": region,
                           "pollExpiresAt": int((time.time() + (95 if mode == "renew" else 335)) * 1000)}
                kimi_login.clear()
                finished = threading.Event()
                kimi_login.update(initial, capture=capture, finished=finished)

                def run():
                    try:
                        renewed = _run_managed_kimi_login(Path(shared_config_dir), region, mode,
                                                         capture, sse_stop.is_set,
                                                         **({"force_on_401": True, "expected_digest": expected_digest}
                                                            if force_on_401 else {}))
                    except (*_LOCAL_PROBE_ERRORS, KeyError, ImportError) as exc:
                        code = str(exc) if type(exc) is kimi_renewal.KimiAuthError else ""
                        config_error = code == "kimi_config_invalid" or capture.snapshot()[2]
                        result = {"state": "failed", **_login_failure("kimicode", config_error)}
                        if code in _KIMI_LOGIN_ERRORS:
                            result.update(errorCode=code, errorMessage=_KIMI_LOGIN_ERRORS[code])
                    else:
                        with login_lock:
                            kimi_login["state"] = "refreshing"
                        refreshed = False
                        try:
                            snap = self._get_quota_pools_snapshot(force_refresh=True, auto_renew=False)
                            pool = (snap.get("pools") or {}).get(kimi_renewal.POOL_ID, {})
                            refreshed = (not (snap.get("cache") or {}).get("stale")
                                         and pool.get("status") == "ok" and bool(pool.get("subPools")))
                        except _LOCAL_PROBE_ERRORS:
                            pass
                        result = {"state": "completed", "renewed": renewed, "quotaRefreshed": refreshed}
                    with login_lock:
                        kimi_login.update(result, ended=time.monotonic())
                        kimi_login.pop("capture", None)
                    finished.set()

                threading.Thread(target=run, name="teamup-kimi-login", daemon=True).start()
                return initial

        def _managed_kimi_login_post(self, data) -> None:
            if (not set(data) <= {"role", "poolId", "region", "mode", "confirmation"}
                    or data.get("mode", "renew") not in ("renew", "switch")
                    or ("confirmation" in data and data.get("mode") != "switch")
                    or ("region" in data and data["region"] not in kimi_renewal.REGIONS)):
                self._draft_error(400, "bad_credential_dialog_request")
                return
            try:
                cc = Path(cc_switch_dir) if cc_switch_dir is not None else cc_switch_engine.default_cc_switch_dir()
                if data.get("poolId") != kimi_renewal.POOL_ID or not quota_pool.managed_kimi_available(cc):
                    self._draft_error(409, "credential_dialog_unavailable")
                    return
                region = kimi_renewal.managed_profile(Path.home()).region
            except _LOCAL_PROBE_ERRORS as exc:
                code = str(exc) if type(exc) is kimi_renewal.KimiAuthError else ""
                self._draft_error(409, code if code in (*_KIMI_LOGIN_ERRORS, "kimi_config_invalid")
                                  else "credential_dialog_unavailable")
                return
            if data.get("region", region) != region:
                self._draft_error(409, "kimi_region_mismatch")
                return
            mode = data.get("mode", "renew")
            if mode == "switch":
                with login_lock:
                    if kimi_login.get("state") in ("active", "refreshing"):
                        self._draft_error(409, "credential_dialog_busy")
                        return
                    confirmation = data.get("confirmation")
                    scope = (data["poolId"], region)
                    now = time.monotonic()
                    if confirmation is None:
                        nonce = "confirm-" + secrets.token_hex(16)
                        kimi_confirmation.update(nonce=nonce, scope=scope, expires=now + 60)
                        self._draft_json(200, {"ok": True, "state": "confirmation_required", "confirmation": nonce})
                        return
                    if (not isinstance(confirmation, str) or not re.fullmatch(r"confirm-[0-9a-f]{32}", confirmation)
                            or not secrets.compare_digest(confirmation, kimi_confirmation.get("nonce", ""))
                            or scope != kimi_confirmation.get("scope")
                            or now >= kimi_confirmation.get("expires", 0)):
                        self._draft_error(409, "credential_confirmation_invalid")
                        return
                    kimi_confirmation.clear()
                    started = self._start_managed_kimi_login(region, mode)
            else:
                started = self._start_managed_kimi_login(region, mode)
            self._draft_json(409 if started["state"] == "failed" else 202,
                             {"ok": started["state"] != "failed", "code": started.get("errorCode"), **started})

        def _ops_credential_dialog_post(self) -> None:
            data = self._read_json_post()
            if data is None:
                return
            role = str(data.get("role") or "").strip().lower()
            if role == "kimicode" and (shared_config_dir is not None or "mode" in data):
                self._managed_kimi_login_post(data)
                return
            if set(data) not in ({"role"}, {"role", "poolId"}, {"role", "poolId", "region"}):
                self._draft_error(400, "bad_credential_dialog_request")
                return
            if role not in REAUTH_ROLES:
                self._draft_error(400, "unsupported_credential_role")
                return
            if "region" in data and (role != "kimicode" or data["region"] not in ("mainland-cn", "global")):
                self._draft_error(400, "bad_credential_dialog_request")
                return
            region = None
            if "poolId" in data or role != "zcode":
                pid = data.get("poolId")
                if not isinstance(pid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", pid):
                    self._draft_error(400, "bad_credential_dialog_request")
                    return
                try:
                    pool = (self._get_quota_pools_snapshot(auto_renew=False).get("pools") or {}).get(pid)
                except _LOCAL_PROBE_ERRORS:
                    pool = None
                if not isinstance(pool, dict) or pool.get("reauthRole") != role:
                    self._draft_error(409, "credential_dialog_unavailable")
                    return
                region = data.get("region", pool.get("reauthRegion"))
            pub_dir = Path(shared_config_dir) if shared_config_dir else None
            if callable(credential_dialog_launcher):
                try:
                    outcome = credential_dialog_launcher(role, pub_dir)
                except _LOCAL_PROBE_ERRORS as exc:
                    self._draft_json(409, {"ok": False, "code": "credential_dialog_unavailable",
                                            "error": ops_engine._redact_text(str(exc))})
                    return
                if not isinstance(outcome, dict) or not outcome.get("ok"):
                    self._draft_json(409, {
                        "ok": False,
                        "code": str((outcome or {}).get("code") or "credential_dialog_unavailable"),
                    })
                    return
                self._draft_json(202, {"ok": True, "launched": True, "role": role})
                return
            pool_scope = (data.get("poolId"), region)
            try:
                with login_lock:
                    previous = login_children.get(role)
                    if previous is not None and previous[1].poll() is None:
                        if previous[4] != pool_scope:
                            self._draft_error(409, "credential_dialog_busy")
                            return
                        self._draft_json(202, {"ok": True, "launched": False, "alreadyOpen": True,
                                               "role": role, "state": "active", "loginReceipt": previous[0]})
                        return
                    if role == "zcode":
                        _, status = _credential_profile_and_status(pub_dir)
                        baseline = status.read_bytes() if status.is_file() else None
                        opened = _launch_host_credential_dialog(role, pub_dir)
                        if not opened.get("ok"):
                            self._draft_error(409, str(opened.get("code") or "credential_dialog_unavailable"))
                            return
                        child = opened["process"]
                    else:
                        baseline = None
                        child = _start_official_login(role, pub_dir, region)
                    if role in MANUAL_LOGIN_ROLES:
                        self._draft_json(202, {"ok": True, "launched": True, "role": role, "state": "manual"})
                        return
                    receipt = "login-" + secrets.token_hex(12)
                    login_children[role] = (receipt, child, baseline,
                                            _LoginCapture(child) if role == "kimicode" else None, pool_scope)
            except (*_LOCAL_PROBE_ERRORS, KeyError, ImportError):
                self._draft_error(409, "credential_dialog_unavailable")
                return
            self._draft_json(202, {"ok": True, "launched": True, "role": role, "state": "active", "loginReceipt": receipt})

        def _ops_credential_dialog_get(self, query: str) -> None:
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "origin_denied")
                return
            try:
                fields = self._parse_query(query, max_fields=1)
                receipt = fields.get("receipt", "")
                if set(fields) != {"receipt"} or not re.fullmatch(r"login-[a-f0-9]{24}", receipt):
                    raise ValueError("invalid login receipt")
            except ValueError:
                self._draft_error(400, "bad_credential_dialog_request")
                return
            with login_lock:
                if receipt == kimi_login.get("loginReceipt"):
                    result = {key: value for key, value in kimi_login.items() if key not in ("capture", "ended", "finished")}
                    if result["state"] in ("active", "refreshing"):
                        capture = kimi_login["capture"]
                        result["state"] = "active"
                        if result["mode"] == "switch" and kimi_login["state"] == "active":
                            user_code, verification_url = _kimi_device_challenge(capture, result["region"])
                            if user_code and verification_url:
                                result.update(userCode=user_code, verificationUrl=verification_url)
                    self._draft_json(200, {"ok": True, **result})
                    return
                match = next(((role, info) for role, info in login_children.items() if info[0] == receipt), None)
                if match is None:
                    self._draft_error(404, "login_receipt_not_found")
                    return
                role, (_, child, baseline, capture, _) = match
                code = child.poll()
            state = "active" if code is None else "completed" if code == 0 else "failed"
            if state == "completed" and role == "zcode":
                profile, status = _credential_profile_and_status(shared_config_dir)
                try:
                    current = status.read_bytes()
                    if current == baseline or not profile or model_probe.read_verified_zcode_selection(profile) is None:
                        state = "failed"
                except (ValueError, OSError):
                    state = "failed"
            result = {"ok": True, "state": state}
            if capture is not None:
                user_code, verification_url, config_error = capture.snapshot(finished=state != "active")
                if state == "active" and user_code and verification_url:
                    result.update(userCode=user_code, verificationUrl=verification_url)
            else:
                config_error = False
            if state == "failed":
                result.update(_login_failure(role, config_error))
            self._draft_json(200, result)

        def _kimi_subscription_open_post(self) -> None:
            from trisession.admin_auth import active_console_session_id
            from trisession.cc_switch_engine import _medium_desktop_identity

            data = self._read_json_post(max_bytes=32)
            if data is None:
                return
            if data:
                self._draft_error(400, "bad_request")
                return
            token = get_current_windows_token_identity()
            if (os.name != "nt" or not _medium_desktop_identity(token)
                    or not token.session_id or token.session_id != active_console_session_id()):
                self._draft_error(403, "medium_desktop_required")
                return
            try:
                os.startfile(_KIMI_SUBSCRIPTION_URL, "open")
            except OSError:
                self._draft_error(503, "subscription_open_unavailable")
                return
            self._draft_json(200, {"ok": True})

        def do_POST(self) -> None:  # noqa: N802
            path, _, _ = self.path.partition("?")
            if not self._check_cli_header(path):
                return
            if not shared or draft_call is None:
                self.send_error(501)
                return
            if path == CLI_DISPATCH_PATH:
                self._cli_dispatch_post()
                return
            if path == CLI_PROFILE_IMPORT_PATH:
                self._cli_profile_import_post()
                return
            if path == PROJECT_MOUNTS_PATH:
                self._project_mounts()
                return
            if path == PROJECTS_PATH:
                self._projects_post()
                return
            if path == PROJECT_RENAME_PATH:
                self._projects_rename_post()
                return
            if path == PROJECT_DELETE_PATH:
                self._projects_delete_post()
                return
            if match := TASK_MESSAGES_RE.fullmatch(path):
                self._task_messages_post(match.group(1))
                return
            if match := TASK_MANAGE_RE.fullmatch(path):
                self._task_manage_post(match.group(1))
                return
            if path == PROVIDERS_SWITCH_PATH:
                self._providers_switch_post()
                return
            if path == MODELS_DEFAULT_PATH:
                self._models_default_post()
                return
            if path == LEAD_PLAN_PATH:
                self._lead_plan_post()
                return
            if path == LEAD_DISCUSS_PATH:
                self._lead_discuss_post()
                return
            if path == LEAD_BAKEOFF_SUMMARY_PATH:
                self._lead_bakeoff_summary_post()
                return
            if path == LEAD_BLUEPRINT_PATH:
                self._lead_blueprint_post()
                return
            if path == LEAD_BLUEPRINT_REVISE_PATH:
                self._lead_blueprint_revise_post()
                return
            if match := TASK_GATE_DECIDE_RE.fullmatch(path):
                self._task_gate_decide_post(match.group(1), match.group(2))
                return
            if path == QUOTA_POOLS_REFRESH_PATH:
                self._quota_pools_refresh_post()
                return
            if path == POLICY_REQUEST_PATH:
                self._policy_request_post()
                return
            if path == LEAD_CONTROLLER_REQUEST_PATH:
                self._lead_controller_request_post()
                return
            if path == SESSIONS_REBIND_REQUEST_PATH:
                self._sessions_rebind_request_post()
                return
            if path == OPS_CLI_REPIN_PATH:
                data = self._read_json_post()
                if data is None:
                    return
                if set(data) != {"role"} or data["role"] not in ("dsh", "zcode"):
                    self._draft_error(400, "repin_invalid_request")
                    return
                self._enqueue_admin_post("enqueue_cli_repin", payload={"role": data["role"]})
                return
            if path == APPROVAL_FOCUS_PATH:
                self._approval_focus_post()
                return
            if path == KIMI_SUBSCRIPTION_OPEN_PATH:
                self._kimi_subscription_open_post()
                return
            if path == OPS_TRAY_FOCUS_PATH:
                self._ops_tray_focus_post()
                return
            if path == OPS_CREDENTIAL_DIALOG_PATH:
                self._ops_credential_dialog_post()
                return
            if path == HOST_MODES_PATH:
                self._host_modes_post()
                return
            if path == REVIEWS_RUN_PATH:
                self._reviews_run_post()
                return
            if path == TELEMETRY_EVENT_PATH:
                self._telemetry_event_post()
                return
            if self.path not in (DRAFT_PROPOSE_PATH, DRAFT_CHAT_PATH):
                self._reject_post(404, "not_found")
                return
            if not self._workbench_origin():
                self._reject_post(403, "draft_origin_denied")
                return
            types = self.headers.get_all("Content-Type", [])
            if len(types) != 1 or self.headers.get_content_type() != "application/json":
                self._reject_post(415, "draft_json_required")
                return
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get_all("Transfer-Encoding") is not None
                    or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,5}", lengths[0])):
                self._reject_post(400, "bad_task_draft")
                return
            size = int(lengths[0])
            chat = self.path == DRAFT_CHAT_PATH
            if size > (MAX_DRAFT_CHAT_BYTES if chat else MAX_TASK_DRAFT_BYTES):
                self._reject_post(413, "draft_too_large")
                return
            self.connection.settimeout(SHARED_PIPE_TIMEOUT_SECONDS)
            try:
                raw = self.rfile.read(size)
            except OSError:
                self._draft_error(400, "bad_task_draft")
                return
            if len(raw) != size:
                self._draft_error(400, "bad_task_draft")
                return
            raw_disc = str(self.headers.get("X-TeamUp-Discussion-Id") or "").strip()
            disc_hdr = raw_disc if re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", raw_disc) else ""
            scope_hdr = str(self.headers.get("X-TeamUp-Discussion-Scope") or "").strip()
            if not chat and ((raw_disc and not disc_hdr)
                             or (scope_hdr and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", scope_hdr))):
                self._draft_error(400, "invalid_discussion_id")
                return
            def _submit_with_origin(op, **draft):
                req_id = draft.get("request_id")
                with lead_session_lock:
                    if any(_is_discussion_locked_any_scope(ref) for ref in {disc_hdr, scope_hdr} if ref):
                        return {"ok": False, "code": "discussion_dispatch_locked"}
                    if isinstance(req_id, str) and DRAFT_ID.fullmatch(req_id) and (shared or db_state["path"] is not None):
                        with db_lock, closing(_open_wb_db()) as conn:
                            known = disc_hdr and conn.execute(
                                "SELECT 1 FROM telemetry_events WHERE category='lead' AND action='discuss' "
                                "AND source='protected_backend' AND entity_id=? LIMIT 1", (disc_hdr,),
                            ).fetchone()
                            usage_telemetry.upsert_draft_link(
                                conn, request_id=req_id.lower(), discussion_id=disc_hdr if known else "",
                                state="submitting",
                            )
                            if production_blueprints:
                                if draft.get("projectId", project_store.DEFAULT_PROJECT_ID) != project_store.DEFAULT_PROJECT_ID:
                                    row = conn.execute(
                                        "SELECT blueprint_json FROM workbench_blueprints WHERE project_id=? AND blueprint_id=? AND revision=?",
                                        (draft["projectId"], draft.get("blueprintId"), draft.get("revision")),
                                    ).fetchone()
                                    stored = json.loads(row[0]) if row else {}
                                    workspace = stored.get("projectWorkspace")
                                    if (not workspace or stored.get("blueprintDigest") != draft.get("blueprintDigest")
                                            or draft.get("projectWorkspace", workspace) != workspace):
                                        return {"ok": False, "code": "project_workspace_mismatch"}
                                    draft["projectWorkspace"] = workspace
                                    if draft.get("readonlyMounts", stored.get("readonlyMounts")) != stored.get("readonlyMounts"):
                                        return {"ok": False, "code": "readonly_mount_source_changed"}
                                    if "readonlyMounts" in stored:
                                        draft["readonlyMounts"] = stored["readonlyMounts"]
                                frozen = conn.execute(
                                    "SELECT modes_json FROM workbench_draft_modes WHERE request_id=?", (req_id.lower(),)
                                ).fetchone()
                                if frozen is not None:
                                    modes = json.loads(frozen[0])
                                elif draft.get("blueprintId"):
                                    row = conn.execute(
                                        "SELECT blueprint_json FROM workbench_blueprints WHERE blueprint_id=? AND revision=?",
                                        (draft["blueprintId"], draft.get("revision")),
                                    ).fetchone()
                                    bp = json.loads(row[0]) if row else {}
                                    modes = bp.get("executionModes") if bp.get("blueprintDigest") == draft.get("blueprintDigest") else None
                                else:
                                    modes = self._execution_modes_for_draft(conn, draft)
                                if modes is not None:
                                    draft["executionModes"] = modes
                                    conn.execute("INSERT OR IGNORE INTO workbench_draft_modes VALUES (?, ?)",
                                                 (req_id.lower(), json.dumps(modes, sort_keys=True)))
                            conn.commit()
                    return draft_call(op, **draft)

            try:
                result = _draft_suggestion(raw) if chat else submit_task_draft(_submit_with_origin, raw)
            except (ValueError, RecursionError):
                self._draft_error(400, "bad_task_draft")
                return
            except (OSError, RuntimeError, sqlite3.Error):
                self._draft_error(503, "draft_unavailable")
                return
            if chat:
                self._draft_json(200, result)
            elif isinstance(result, dict) and result.get("code") == "discussion_dispatch_locked":
                self._draft_error(409, "discussion_dispatch_locked")
            else:
                self._draft_result(result, submit=True)

        def _resolve_readable_diff_files(self, task_ref: str, role: str) -> tuple[list[dict[str, Any]], bool] | None:
            if diff_repo_resolver is not None:
                resolved = diff_repo_resolver(task_ref=task_ref, role=role)
                if (not isinstance(resolved, dict)
                        or not resolved.get("repo")
                        or not resolved.get("base")
                        or not resolved.get("commit")):
                    return None
                files, truncated = readable_diff.project_readable_diff(
                    Path(resolved["repo"]),
                    str(resolved["base"]),
                    str(resolved["commit"]),
                )
            else:
                result = readable_diff_fn(task_ref=task_ref, role=role)
                if isinstance(result, tuple) and len(result) == 2:
                    files, truncated = result
                elif isinstance(result, dict) and {"repo", "base", "commit"} <= result.keys():
                    files, truncated = readable_diff.project_readable_diff(
                        Path(result["repo"]),
                        str(result["base"]),
                        str(result["commit"]),
                    )
                elif isinstance(result, dict) and isinstance(result.get("files"), list):
                    files = result["files"]
                    truncated = bool(result.get("truncated", False))
                else:
                    return None
            return _redact_readable_files_bounded(
                files,
                initial_truncated=bool(truncated),
                task_ref=task_ref,
                role=role,
            )

        def _readable_diff(self, task_ref: str, role: str) -> None:
            if readable_diff_fn is None and diff_repo_resolver is None:
                self._draft_error(404, "readable_diff_unavailable")
                return
            try:
                resolved = self._resolve_readable_diff_files(task_ref, role)
                if resolved is None:
                    self._draft_error(404, "readable_diff_unavailable")
                    return
                safe_files, bounded_truncated = resolved
            except (ValueError, TypeError, GitOutputLimitError, OSError):
                self._draft_error(404, "readable_diff_unavailable")
                return
            wire = json.dumps({
                "ok": True,
                "taskRef": task_ref,
                "role": role,
                "mode": "readable",
                "truncated": bool(bounded_truncated),
                "files": safe_files,
            }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send(200, wire, "application/json; charset=utf-8")

        def _validated_sealed_diff(self, result, task_ref: str, role: str | None, *, card_id: str | None = None,
                                   readable: bool = False) -> dict[str, Any]:
            if not isinstance(result, dict) or result.get("ok") is not True:
                code = result.get("code") if isinstance(result, dict) else None
                raise RuntimeError("board_diff_not_ready" if code == "board_diff_not_ready" else "diff_unavailable")
            files = result.get("files")
            result_role = result.get("role")
            if (result.get("taskRef") != task_ref
                    or not isinstance(result_role, str) or result_role not in EXTENDED_SHARED_ROLE_NAMES
                    or (role is not None and result_role != role)
                    or (card_id is not None and result.get("cardId") != card_id)
                    or not isinstance(result.get("truncated"), bool) or not isinstance(files, list)):
                raise ValueError("diff_unavailable")
            identity = {"role": result_role, **({"cardId": card_id} if card_id else {})}
            if readable:
                projected, truncated = _redact_readable_files_bounded(
                    files, initial_truncated=result["truncated"], task_ref=task_ref, role=result_role, card_id=card_id,
                )
                return {**identity, "files": projected, "truncated": truncated}
            if len(files) > 16 or any(
                        not isinstance(item, dict)
                        or not isinstance(item.get("path"), str)
                        or not re.fullmatch(r"[A-Za-z0-9_./-]{1,64}", item["path"])
                        or any(part in {"", ".", ".."} for part in item["path"].split("/"))
                        or not isinstance(item.get("diff"), str) or len(item["diff"]) > 49152
                        or not re.fullmatch(r"[\x20-\x7e\n]*", item["diff"])
                        or not validate_unified_diff(item["diff"], path=item["path"])
                        or ("rows" in item and not validate_diff_rows(item["rows"], path=item["path"]))
                        or item.get("status") not in ("added", "modified", "deleted")
                        or item.get("content") not in ("redacted", "omitted")
                        for item in files):
                raise ValueError("diff_unavailable")
            projected = [
                {key: item[key] for key in ("path", "status", "content", "diff", "rows") if key in item}
                for item in files
            ]
            return {**identity, "files": projected, "truncated": result["truncated"]}

        def _reply_if_diff_selection_required(self, result):
            if not isinstance(result, dict) or result.get("code") != "diff_card_selector_required":
                return False
            cards = result.get("cards")
            if (not isinstance(cards, list) or not 2 <= len(cards) <= 16
                    or not all(isinstance(item, str) and CARD_ID.fullmatch(item) for item in cards)
                    or len(set(cards)) != len(cards)):
                return False
            self._draft_json(409, {"ok": False, "code": "diff_card_selector_required", "cards": cards})
            return True

        def _cli_diff(self, query):
            try:
                pairs = parse_qsl(query, strict_parsing=True, max_num_fields=4)
                values = dict(pairs)
                if "file" in values:
                    readable_diff.validate_file_selector(values["file"])
                selector = set(values) & {"role", "card"}
                if (len(query) > 4096 or len(pairs) != len(values) or len(selector) != 1
                        or set(values) - {"file"} != {"task_ref", "mode"} | selector
                        or not re.fullmatch(r"TASK-[0-9A-F]{8}", values["task_ref"])
                        or values["mode"] != "readable"
                        or ("card" in values and not CARD_ID.fullmatch(values["card"]))
                        or ("role" in values and values["role"] not in EXTENDED_SHARED_ROLE_NAMES)):
                    raise ValueError("bad_diff_query")
            except ValueError:
                self._draft_error(400, "bad_diff_query")
                return
            try:
                result = draft_call("board_diff", deployment_id=deployment_id, task_ref=values["task_ref"],
                                    readable=True, **{key: values[key] for key in selector | {"file"} if key in values})
            except (OSError, RuntimeError, ValueError):
                self._draft_error(503, "diff_unavailable")
                return
            if not isinstance(result, dict) or result.get("ok") is not True:
                if not self._reply_if_diff_selection_required(result):
                    code = result.get("code") if isinstance(result, dict) else None
                    self._draft_error(404, "diff_file_not_found" if code == "diff_file_not_found"
                                      else "readable_diff_unavailable")
                return
            if result.get("taskRef") != values["task_ref"] or not isinstance(result.get("files"), list):
                self._draft_error(503, "diff_unavailable")
                return
            wire = json.dumps({**result, "mode": "readable"}, ensure_ascii=False,
                              separators=(",", ":")).encode("utf-8")
            if len(wire) > readable_diff.MAX_DIFF_BYTES:
                self._draft_error(503, "diff_unavailable")
                return
            self._send(200, wire, "application/json; charset=utf-8")

        def _diff(self, query):
            if self._cli_request:
                self._cli_diff(query)
                return
            if not self._workbench_origin(browser_read=True):
                self._draft_error(403, "diff_origin_denied")
                return
            try:
                if len(query) > 4096:
                    raise ValueError("invalid diff query")
                pairs = parse_qsl(query, strict_parsing=True, max_num_fields=4)
                values = dict(pairs)
                if "file" in values:
                    readable_diff.validate_file_selector(values["file"])
                    values.setdefault("mode", "readable")
                    if not production_blueprints:
                        raise ValueError("invalid diff query")
                selector = set(values) & {"role", "card"}
                if (len(pairs) != len(values) or len(selector) != 1
                        or not ({"task_ref"} | selector) <= set(values) <= ({"task_ref", "mode", "file"} | selector)
                        or not re.fullmatch(r"TASK-[0-9A-F]{8}", values["task_ref"])
                        or ("card" in values and (not production_blueprints or not CARD_ID.fullmatch(values["card"])))
                        or values.get("mode", "readable") != "readable"):
                    raise ValueError("invalid diff query")
                snap_val, _, _ = self._snapshot()
                if production_blueprints and ((snap_val or {}).get("task") or {}).get("id") != values["task_ref"]:
                    snap_val, error = self._selected_task_snapshot(values["task_ref"])
                    if snap_val is None:
                        self._draft_error(404 if error == "unknown_task" else 503, error)
                        return
                snap_task = snap_val.get("task") if isinstance(snap_val, Mapping) and isinstance(snap_val.get("task"), Mapping) else {}
                bakeoff_meta = snap_task.get("bakeoff") if isinstance(snap_task.get("bakeoff"), Mapping) else {}
                active_lead = str(
                    bakeoff_meta.get("leadRole")
                    or snap_task.get("leadRole")
                    or (snap_val.get("leadRole") if isinstance(snap_val, Mapping) else "")
                    or "codex"
                ).strip().lower()
                if active_lead not in lead_router.CONTROLLERS:
                    active_lead = "codex"
                roles = SHARED_ROLE_NAMES.keys() - {active_lead}
                if draft_call is not None and isinstance(snap_val, Mapping) and any(
                        isinstance(agent, Mapping) and agent.get("id") == "zcode"
                        for agent in snap_val.get("agents") or []):
                    roles.add("zcode")
                if "role" in values and values["role"] not in roles:
                    raise ValueError("invalid diff query")
            except ValueError:
                self._draft_error(400, "bad_diff_query")
                return
            readable = values.get("mode") == "readable"
            if readable and "card" not in values and (readable_diff_fn is not None or diff_repo_resolver is not None or draft_call is None):
                self._readable_diff(values["task_ref"], values["role"])
                return
            try:
                source_view = bool(readable and production_blueprints)
                result = draft_call("board_diff", deployment_id=deployment_id, task_ref=values["task_ref"],
                                    **{key: values[key] for key in selector | {"file"} if key in values},
                                    **({"readable": True} if source_view else {}))
                if "role" in values and self._reply_if_diff_selection_required(result):
                    return
                if isinstance(result, dict) and result.get("code") == "diff_file_not_found":
                    self._draft_error(404, "diff_file_not_found")
                    return
                validated = self._validated_sealed_diff(result, values["task_ref"], values.get("role"),
                                                       card_id=values.get("card"), readable=source_view)
            except RuntimeError as exc:
                if readable:
                    self._draft_error(404, "readable_diff_unavailable")
                else:
                    self._draft_error(404 if str(exc) == "board_diff_not_ready" else 503, "diff_unavailable")
                return
            except (OSError, ValueError):
                self._draft_error(503, "diff_unavailable")
                return
            body = {
                "ok": True,
                **({"mode": "readable"} if readable else {}),
                "taskRef": values["task_ref"],
                "role": validated["role"],
                **({"cardId": validated["cardId"]} if "cardId" in validated else {}),
                "truncated": validated["truncated"],
                "files": validated["files"],
            }
            wire = json.dumps(body, ensure_ascii=not source_view, separators=(",", ":")).encode("utf-8")
            if len(wire) > (readable_diff.MAX_DIFF_BYTES if source_view else MAX_DIFF_BYTES):
                self._draft_error(503, "diff_unavailable")
                return
            self._send(200, wire, "application/json; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802
            path, _, query = self.path.partition("?")
            if path == CLI_PROOF_PATH:
                self._cli_proof(query)
                return
            if not self._check_cli_header(path):
                return
            if path == PROJECT_MOUNTS_PATH and shared and draft_call is not None:
                self._project_mounts(query)
                return
            if path == CLI_TASKS_PATH and shared and draft_call is not None:
                self._cli_tasks_get(query)
                return
            if path == CLI_EXPORT_PATH and shared and draft_call is not None:
                self._cli_export_get(query)
                return
            if shared and not self._local_host():
                if (path in (DRAFT_PENDING_PATH, MODELS_PATH, QUOTA_POOLS_PATH)
                        or TASK_CONCLUSIONS_RE.fullmatch(path)):
                    self._draft_error(403, "origin_denied")
                else:
                    self._send(400, b"bad host", "text/plain; charset=utf-8")
                return
            if path == "/api/snapshot" and shared:
                if not self._workbench_origin(browser_read=True):
                    self._draft_error(403, "origin_denied")
                    return
                if not query:
                    value, online, last_ok = self._snapshot()
                    self._draft_json(200 if value is not None else 503, {
                        "ok": value is not None, "online": online, "stale": not online,
                        "lastSuccessAt": last_ok, "snapshot": value,
                    })
                    return
                try:
                    pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=1)
                except ValueError:
                    pairs = []
                if (len(pairs) != 1 or pairs[0][0] != "task_ref"
                        or not re.fullmatch(r"TASK-[A-F0-9]{8}", pairs[0][1])):
                    self._draft_error(400, "bad_task_query")
                    return
                if draft_call is None:
                    self._draft_error(503, "snapshot_unavailable")
                    return
                task_ref = pairs[0][1]
                value, error = self._selected_task_snapshot(task_ref)
                if error == "unknown_task":
                    replay = self._stored_history_snapshot(task_ref)
                    if replay:
                        self._draft_json(200, {"ok": True, "online": True, "stale": False, **replay})
                        return
                if error:
                    self._draft_error(404 if error == "unknown_task" else 503, error)
                    return
                self._draft_json(200, {"ok": True, "online": True, "stale": False, "snapshot": value})
                return
            if path == DRAFT_STATUS_PATH and shared and draft_call is not None:
                self._draft_status(query)
                return
            if path == DRAFT_PENDING_PATH and shared and draft_call is not None:
                self._drafts_pending_get(query)
                return
            if path == DIFF_PATH and shared and draft_call is not None:
                self._diff(query)
                return
            if path == PROJECTS_PATH and shared and draft_call is not None:
                self._projects_get(query)
                return
            if (match := TASK_MESSAGES_RE.fullmatch(path)) and shared and draft_call is not None:
                self._task_messages_get(match.group(1), query)
                return
            if (match := TASK_CONCLUSIONS_RE.fullmatch(path)) and shared and draft_call is not None:
                self._task_conclusions_get(match.group(1), query)
                return
            if path == MODELS_PATH and shared and draft_call is not None:
                self._models_get()
                return
            if path == QUOTA_POOLS_PATH and shared and draft_call is not None:
                self._quota_pools_get()
                return
            if path == QUOTA_POOLS_REFRESH_PATH and shared and draft_call is not None:
                self._draft_error(405, "method_not_allowed")
                return
            if path == EVENTS_PATH and shared and draft_call is not None:
                self._events_get(query)
                return
            if path == REVIEWS_PATH and shared and draft_call is not None:
                self._reviews_get(query)
                return
            if path == OPS_STATUS_PATH and shared and draft_call is not None:
                self._ops_status_get()
                return
            if path == OPS_CREDENTIAL_DIALOG_PATH and shared and draft_call is not None:
                self._ops_credential_dialog_get(query)
                return
            if path == HOST_MODES_PATH and shared and draft_call is not None:
                if self._workbench_origin(browser_read=True):
                    self._draft_json(200, self._host_modes_body())
                else:
                    self._draft_error(403, "origin_denied")
                return
            if path == OPS_REWIRE_STATUS_PATH and shared and draft_call is not None:
                self._ops_rewire_status_get()
                return
            if path == OPS_UPGRADE_STATUS_PATH and shared and draft_call is not None:
                self._ops_upgrade_status_get()
                return
            if path == APPROVALS_HISTORY_PATH and shared and draft_call is not None:
                self._approvals_history_get(query)
                return
            if path == QUOTAS_PATH and shared and draft_call is not None:
                self._quotas_get()
                return
            if path == PROVIDERS_PATH and shared and draft_call is not None:
                self._providers_get()
                return
            if path == TELEMETRY_SUMMARY_PATH and shared and draft_call is not None:
                self._telemetry_summary_get(query)
                return
            if path == TELEMETRY_REPORT_PATH and shared and draft_call is not None:
                self._telemetry_report_get(query)
                return
            if path in ("/", "/index.html"):
                page = (VENDOR / "index.html").read_bytes()
                if shared:
                    if draft_call is None:
                        page = page.replace(b"connect-src 'self'", b"connect-src 'none'")
                        refresh = f'<meta http-equiv="refresh" content="{SHARED_REFRESH_SECONDS}">'.encode("ascii")
                    else:
                        page = page.replace(b"connect-src 'none'", b"connect-src 'self'")
                        refresh = b'<script defer src="workbench.js"></script>'
                    page = page.replace(b'<script defer src="window-status.js"></script>', refresh)
                    page = page.replace("三原协作 · 进度窗".encode(), "Team up · 六端看板".encode())
                    page = page.replace("只读设计 · 不连接原会话".encode(), "只读看板 · 同账本快照".encode())
                    page = page.replace("离线 Demo · 无网络请求".encode(), "批准请到 Team up 人工确认窗".encode())
                    page = page.replace("请启用 JavaScript 以读取本地合成样例；本页面不会联网。".encode(),
                                        "请启用 JavaScript 以读取本地只读快照。".encode())
                self._send(200, page, "text/html; charset=utf-8")
                return
            if path == "/snapshot.js":
                value, online, last_ok = self._snapshot()
                _project_protected_snapshot_events(value)
                meta = {"online": bool(online), "stale": not bool(online),
                        "lastSuccessAt": last_ok}
                body = ("window.SANYUAN_WINDOW_META = " + json.dumps(meta)
                        + ";\nwindow.SANYUAN_SAMPLE = " + json.dumps(value)
                        + ";\n" + (SHARED_STATUS_JS if shared else "")).encode("utf-8")
                self._send(200, body, "text/javascript; charset=utf-8")
                return
            if path == "/api/board/snapshot" and not shared:
                value, online, last_ok = self._snapshot()
                if value is None:
                    self._send(503, json.dumps({"ok": False, "online": False,
                                                "stale": True, "lastSuccessAt": last_ok,
                                                "error": "offline"},
                                               ensure_ascii=False).encode("utf-8"),
                               "application/json; charset=utf-8")
                    return
                body = json.dumps({"ok": True, "online": bool(online),
                                   "stale": not bool(online), "lastSuccessAt": last_ok,
                                   "snapshot": value}, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
                return
            name = path.lstrip("/")
            target = VENDOR / name
            if (not shared or name in SHARED_ASSETS) and target.is_file() and target.parent == VENDOR:
                suffix = target.suffix
                content_type = ("text/javascript" if suffix == ".js" else
                                "text/css" if suffix == ".css" else "application/octet-stream")
                body = target.read_bytes()
                if shared and name == "app.js":
                    names = json.dumps({**SHARED_ROLE_NAMES, "kimi": "Kimi Code", "all": "六端"})
                    prior = '{ codex: "Codex", dsh: "DSH", kimi: "Kimi Code", all: "三端" }'.encode()
                    if body.count(prior) == 1:
                        body = body.replace(prior, names.encode("ascii"), 1)
                self._send(200, body, content_type + "; charset=utf-8")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

    return Handler



class SharedWindowState:
    """Refresh the read-only cache independently of browser requests."""

    def __init__(self, reader, refresh=SHARED_REFRESH_SECONDS, on_snapshot=None):
        self.reader = reader
        self.refresh = refresh
        self._value = (None, True, "")
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._on_snapshot = on_snapshot

    def snapshot(self):
        with self._lock:
            return self._value

    def refresh_now(self):
        with self._refresh_lock:
            try:
                snapshot = self.reader()
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                with self._lock:
                    cached, _, last_ok = self._value
                    self._value = (cached, True, last_ok)
            else:
                with self._lock:
                    self._value = (snapshot, False, time.strftime("%H:%M:%S"))
            return self.snapshot()

    def poll(self, stop):
        while not stop.is_set():
            snapshot, offline, _ = self.refresh_now()
            if not offline:
                cb = getattr(self, "_on_snapshot", None)
                if callable(cb):
                    try:
                        cb(snapshot)
                    except Exception:
                        pass
            stop.wait(self.refresh)


def _shared_channel(config_dir: Path):
    token = get_current_windows_token_identity()
    if (token.source != "windows_process_token" or not token.identity_complete
            or token.integrity_level != "Medium" or token.elevated is not False
            or token.is_admin is not False or token.ui_access is not False):
        raise ValueError("共享看板必须从普通权限的 Windows 桌面启动")
    descriptor = load_coordinator_client(config_dir)
    if descriptor is None:
        raise ValueError("缺少受保护的协调器连接描述")

    def call(op, **values):
        timeout = 120 if op == "export_project_bundle" else min(SHARED_PIPE_TIMEOUT_SECONDS, descriptor["pipe_io_timeout_sec"])
        return call_admin_pipe(
            descriptor["coordinator_pipe"], {"op": op, **values},
            expected_server_sid=descriptor["service_sid"], expected_server_mode=descriptor["service_sid_mode"],
            require_server_identity=True, timeout_sec=timeout,
        )

    return descriptor, call


def _shared_reader(config_dir: Path, *, channel=None):
    descriptor, call = channel or _shared_channel(config_dir)

    def read() -> dict[str, Any]:
        result = call("board_snapshot", deployment_id=descriptor["deployment_id"])
        if (not isinstance(result, dict) or result.get("ok") is not True
                or result.get("deploymentId") != descriptor["deployment_id"]):
            raise ValueError("共享看板不可用")
        snapshot = result.get("snapshot")
        if not isinstance(snapshot, dict) or snapshot.get("contractVersion") != "2.2.0":
            raise ValueError("共享看板契约不匹配")
        return snapshot

    return read


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--board-url", default="http://127.0.0.1:8765")
    parser.add_argument("--token", default=os.environ.get("TRISESSION_BOARD_TOKEN", ""))
    parser.add_argument("--task", default="")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--shared-config-dir", type=Path)
    parser.add_argument("--workbench-db", type=Path)
    parser.add_argument("--enable-pinned-lead-cli", action="store_true")
    parser.add_argument("--detach-console", action="store_true")
    args = parser.parse_args(argv)
    shared = args.shared_config_dir is not None
    if shared and (args.demo or args.task):
        parser.error("共享看板使用当前任务")
    if not shared and not args.demo and not args.token:
        parser.error("实时窗口需要 TRISESSION_BOARD_TOKEN")
    draft_call = None
    if shared:
        try:
            channel = _shared_channel(args.shared_config_dir)
            state = SharedWindowState(_shared_reader(args.shared_config_dir, channel=channel))
            if channel[0]["deployment_id"].startswith("DEP-SIX-PROD-"):
                draft_call = channel[1]
        except ValueError as exc:
            parser.error(str(exc))
    else:
        state = None if args.demo else WindowState(args.board_url, args.token, args.task, 2, contract="2.2")
    dep_id = channel[0]["deployment_id"] if shared else ""
    wb_db = args.workbench_db
    profile_path = None
    legacy_workbench_root = Path(tempfile.gettempdir()) / "teamup-workbench"
    safe_dep = re.sub(r"[^A-Za-z0-9._-]", "_", dep_id or "local")
    if shared and draft_call is not None and wb_db is None:
        filename = f"{safe_dep}.sqlite3"
        if os.name == "nt" and os.environ.get("LOCALAPPDATA") and re.fullmatch(r"DEP-SIX-PROD-[a-f0-9]{8}", dep_id):
            profile_path = Path(os.environ["LOCALAPPDATA"]) / "TeamUp/user-profile.json"
            wb_db = user_profile.workbench_database(profile_path, filename)
        else:
            wb_db = legacy_workbench_root / filename
    stop = threading.Event()
    cache_lock = threading.Lock()
    ops_cache: dict[str, Any] = {"ts": 0.0, "val": None}
    quota_cache: dict[str, Any] = {"ts": 0.0, "val": None}

    def _default_ops_provider() -> dict[str, Any] | None:
        if not shared:
            return None
        with cache_lock:
            now_m = time.monotonic()
            if ops_cache["val"] is not None and (now_m - ops_cache["ts"]) < 5.0:
                return ops_cache["val"]
        try:
            res = ops_engine.probe_local_ops_state(args.shared_config_dir, deployment_id=dep_id)
        except _LOCAL_PROBE_ERRORS:
            return None
        with cache_lock:
            ops_cache["val"] = res
            ops_cache["ts"] = time.monotonic()
        return res

    def _default_quotas_provider() -> dict[str, Any]:
        with cache_lock:
            now_m = time.monotonic()
            if quota_cache["val"] is not None and (now_m - quota_cache["ts"]) < 5.0:
                return quota_cache["val"]
        try:
            local_q = quota_collector.collect_quotas()
        except _LOCAL_PROBE_ERRORS:
            local_q = None
        try:
            cc_snap = cc_switch_engine.read_cc_switch_snapshot(
                cc_switch_engine.default_cc_switch_dir(),
                local_quotas=local_q,
            )
            res = cc_snap.get("quotas") or {}
        except _LOCAL_PROBE_ERRORS:
            res = quota_telemetry.project_quota(local_q)
        with cache_lock:
            quota_cache["val"] = res
            quota_cache["ts"] = time.monotonic()
        return res

    switch_store = (
        cc_switch_engine.SwitchQueueStore(Path(tempfile.gettempdir()) / "teamup-workbench" / f"provider-switches-{safe_dep}.json")
        if shared and draft_call is not None
        else None
    )
    cli_token = secrets.token_hex(32) if draft_call is not None and os.name == "nt" else ""
    handler = make_handler(
        state,
        args.demo,
        shared=shared,
        draft_call=draft_call,
        deployment_id=dep_id,
        shared_config_dir=args.shared_config_dir,
        workbench_db_path=wb_db, user_profile_path=profile_path, legacy_workbench_root=legacy_workbench_root,
        enable_local_lead_cli=bool(args.enable_pinned_lead_cli),
        ops_provider=_default_ops_provider if (shared and draft_call is not None) else None,
        quotas_provider=_default_quotas_provider if (shared and draft_call is not None) else None,
        cc_switch_dir=cc_switch_engine.default_cc_switch_dir() if (shared and draft_call is not None) else None,
        provider_switch_store=switch_store,
        stop_event=stop,
        cli_token=cli_token,
    )
    class _BoardHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = os.name != "nt"

    server = _BoardHTTPServer(("127.0.0.1", args.port), handler)
    server.daemon_threads = True
    if cli_token:
        try:
            cli_session.publish(server.server_port, dep_id, cli_token, WINDOW_DIR.parent / "scripts" / "teamup_cli.py")
        except (OSError, KeyError, ValueError):
            handler._cli_token = ""
            print("cli_session_publish_failed", file=sys.stderr)
    if args.detach_console and shared and os.name == "nt":
        detach_console()
    else:
        print(f"Kimi 只读窗: http://127.0.0.1:{server.server_port}/", flush=True)
    poller = threading.Thread(target=state.poll, args=(stop,), daemon=True) if shared else None
    if poller:
        poller.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
        if poller:
            poller.join(SHARED_PIPE_TIMEOUT_SECONDS + 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
