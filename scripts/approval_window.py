"""Local approval UI. Run from a protected install as the registered confirmation user."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import math
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from uuid import uuid4

INSTALL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(INSTALL_ROOT / "src"))
from trisession import cc_switch_engine, ops_engine, policy_bridge  # noqa: E402
from trisession.shared_task_start import DRAFT_OPTIONS, LEAD_CONTROLLERS  # noqa: E402
from trisession.admin_auth import (  # noqa: E402
    BUILTIN_ADMINS_SID, OWNER_SECURITY_INFORMATION, SE_FILE_OBJECT, call_admin_pipe, detach_console,
    get_current_windows_token_identity, load_coordinator_client, verify_protected_path,
)


MAX_TASK_DRAFT_BYTES = 65536


def submit_task_draft(call, raw):
    if not raw or len(raw) > MAX_TASK_DRAFT_BYTES:
        raise ValueError("任务草案大小无效")

    def unique_fields(pairs):
        fields = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError("任务草案字段重复")
            fields[key] = value
        return fields

    draft = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_fields)
    required = {"request_id", "title", "scope", "plan"}
    if not isinstance(draft, dict) or not required <= draft.keys() <= required | DRAFT_OPTIONS:
        raise ValueError("任务草案字段不符")
    return call("propose_task", **draft)

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config-dir", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    window = commands.add_parser("window")
    window.add_argument("--same-desktop-high", action="store_true")
    window.add_argument("--detach-console", action="store_true")
    window.add_argument("--registration-path", type=Path, default=None)
    window.add_argument("--no-auto-hide", action="store_true")
    window.add_argument("--cc-switch-dir", type=Path, default=None)
    register = commands.add_parser("register")
    register.add_argument("--connection-id", required=True)
    register.add_argument("--credential-sha", required=True)
    propose = commands.add_parser("propose")
    propose.add_argument("draft", type=Path)
    args = parser.parse_args()
    if args.command == "window" and args.detach_console:
        detach_console()
    descriptor = load_coordinator_client(args.config_dir)
    if descriptor is None:
        print("缺少受保护的协调器连接描述", file=sys.stderr)
        return 2

    def call(op: str, **values):
        return call_admin_pipe(
            descriptor["coordinator_pipe"], {"op": op, **values},
            timeout_sec=min(3.0, descriptor["pipe_io_timeout_sec"]),
            expected_server_sid=descriptor["service_sid"],
            expected_server_mode=descriptor["service_sid_mode"],
            require_server_identity=True,
        )

    if args.command == "register":
        result = call("approval_register", endpoint_id="dsh", connection_id=args.connection_id,
                      credential_sha=args.credential_sha)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 2
    if args.command == "propose":
        with args.draft.open("rb") as stream:
            raw = stream.read(MAX_TASK_DRAFT_BYTES + 1)
        result = submit_task_draft(call, raw)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 2

    token = get_current_windows_token_identity() if os.name == "nt" else None
    if args.same_desktop_high or (token and (token.elevated or token.integrity_level == "High")):
        from trisession.windows_approval import protect_high_window

        try:
            protect_high_window(INSTALL_ROOT)
        except OSError:
            print("无法验证 High IL 审批进程及受保护安装", file=sys.stderr)
            return 2
    reg_path = args.registration_path
    if (reg_path is None and args.same_desktop_high
            and os.name == "nt" and verify_protected_path(args.config_dir)):
        reg_path = args.config_dir / "approval-window.json"
    dep_id = str(descriptor.get("deployment_id") or "")
    cc_dir = args.cc_switch_dir
    home_dir = cc_dir.parent if cc_dir is not None else None
    switch_store = None
    if dep_id:
        safe_dep = re.sub(r"[^A-Za-z0-9._-]", "_", dep_id)
        try:
            with cc_switch_engine.desktop_profile_io():
                if args.same_desktop_high:
                    cc_switch_engine.reconcile_incomplete_switches(cc_switch_dir=cc_dir, home_dir=home_dir)
                switch_store = cc_switch_engine.SwitchQueueStore(
                    Path(tempfile.gettempdir()) / "teamup-workbench" / f"provider-switches-{safe_dep}.json"
                )
        except Exception:
            switch_store = None
            print("Provider switching is unavailable; other approvals remain available.", file=sys.stderr)
    return run_window(
        call,
        manual_binding=args.same_desktop_high
        and descriptor.get("deployment_id", "").startswith("DEP-SIX-PROD-"),
        registration_path=reg_path,
        require_protected_registration=bool(
            args.same_desktop_high or (token and (token.elevated or token.integrity_level == "High"))
        ),
        auto_hide_when_idle=bool(args.same_desktop_high and not args.no_auto_hide),
        provider_switch_store=switch_store,
        cc_switch_dir=cc_dir,
        home_dir=home_dir,
    )


def _current_process_creation_time() -> int:
    if os.name != "nt":
        raise OSError("process creation time requires Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    ft_create, ft_exit, ft_kernel, ft_user = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
    if not kernel32.GetProcessTimes(
        kernel32.GetCurrentProcess(),
        ctypes.byref(ft_create),
        ctypes.byref(ft_exit),
        ctypes.byref(ft_kernel),
        ctypes.byref(ft_user),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    value = (int(ft_create.dwHighDateTime) << 32) | int(ft_create.dwLowDateTime)
    if value <= 0:
        raise OSError("invalid process creation time")
    return value


def _top_level_hwnd(app) -> int:
    raw_id = int(app.winfo_id())
    if os.name == "nt":
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND
            root_hwnd = int(user32.GetAncestor(wintypes.HWND(raw_id), 2) or 0)
            if root_hwnd > 0:
                return root_hwnd
        except Exception:
            pass
    try:
        frame = app.wm_frame()
        if isinstance(frame, str) and frame not in ("", "0x0"):
            parsed = int(frame, 16)
            if parsed > 0:
                return parsed
    except Exception:
        pass
    return raw_id


def build_window_registration(
    *,
    pid: int | None = None,
    hwnd: int,
    title: str = policy_bridge.WINDOW_TITLE,
    creation_time: int | None = None,
    executable_path: str | None = None,
    registration_path: str | Path,
    protected: bool = True,
) -> dict:
    """Build a registration descriptor compatible with policy_bridge._verify_high_il_process."""
    if protected is not True:
        raise ValueError("window registration must set protected=True")
    resolved_pid = os.getpid() if pid is None else pid
    if type(resolved_pid) is not int or resolved_pid <= 0:
        raise ValueError("pid must be a positive integer")
    if type(hwnd) is not int or hwnd <= 0:
        raise ValueError("hwnd must be a positive integer")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be a non-empty string")
    resolved_ctime = _current_process_creation_time() if creation_time is None else creation_time
    if type(resolved_ctime) is not int or resolved_ctime <= 0:
        raise ValueError("creation_time must be a positive integer")
    resolved_exe = os.path.abspath(sys.executable) if executable_path is None else str(executable_path)
    if not resolved_exe.strip():
        raise ValueError("executable_path must be non-empty")
    if not isinstance(registration_path, (str, Path)) or not str(registration_path).strip():
        raise ValueError("registration_path must be non-empty")

    return {
        "protected": True,
        "pid": resolved_pid,
        "hwnd": hwnd,
        "title": title,
        "creation_time": resolved_ctime,
        "executable_path": resolved_exe,
        "registration_path": str(registration_path),
    }


def write_window_registration(
    registration: dict,
    path: str | Path | None = None,
    *,
    require_protected: bool = False,
) -> Path:
    """Atomically persist a validated High IL window registration JSON descriptor."""
    target = Path(path if path is not None else registration.get("registration_path", ""))
    if not str(target).strip():
        raise ValueError("registration_path required")
    if require_protected and not verify_protected_path(target.parent):
        raise PermissionError("unprotected registration directory")
    normalized = build_window_registration(
        pid=registration.get("pid"),
        hwnd=registration.get("hwnd"),
        title=registration.get("title", policy_bridge.WINDOW_TITLE),
        creation_time=registration.get("creation_time"),
        executable_path=registration.get("executable_path"),
        registration_path=str(target),
        protected=registration.get("protected") is True,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        # Keep the public directory's inherited read-only ACL. The process
        # token's default file owner need not be the Administrators group.
        with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, prefix=f".{target.name}.",
                                         suffix=".tmp", encoding="utf-8", delete=False) as stream:
            tmp_path = Path(stream.name)
            json.dump(normalized, stream, ensure_ascii=False, indent=2)
        if require_protected:
            _set_registration_owner(tmp_path)
            if not verify_protected_path(tmp_path):
                raise PermissionError("unprotected registration file")
        os.replace(tmp_path, target)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return target


def _set_registration_owner(path: Path) -> None:
    """Anchor the newly created publication to the built-in Administrators group."""
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    convert_sid = advapi.ConvertStringSidToSidW
    convert_sid.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    convert_sid.restype = wintypes.BOOL
    set_security = advapi.SetNamedSecurityInfoW
    set_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             *([ctypes.c_void_p] * 4)]
    set_security.restype = wintypes.DWORD
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p

    owner = ctypes.c_void_p()
    if not convert_sid(BUILTIN_ADMINS_SID, ctypes.byref(owner)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        result = set_security(str(path), SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION, owner, None, None, None)
        if result:
            raise ctypes.WinError(result)
    finally:
        kernel.LocalFree(owner)


def clear_window_registration(path: str | Path | None) -> None:
    if path is None:
        return
    try:
        target = Path(path)
        if target.is_file():
            target.unlink()
    except OSError:
        pass


def normalize_policy_request(request: dict | None) -> dict | None:
    """Validate and normalize a pending policy-change request for High IL preview."""
    if not isinstance(request, dict):
        return None
    raw_target = request.get("target_policy", request.get("policy"))
    normalized = policy_bridge.normalize_policy(raw_target)
    return {
        "status": "pending_approval",
        "applied": False,
        "requires_high_il": True,
        "target_policy": normalized,
        "target_label": policy_bridge.policy_label(normalized),
        "requested_by": str(request.get("requested_by") or "workbench").strip() or "workbench",
        "reason": str(request.get("reason") or "").strip(),
        "requested_at": str(request.get("requested_at") or ""),
    }


def format_policy_request_preview(request: dict) -> str:
    norm = normalize_policy_request(request)
    if norm is None:
        return ""
    parts = [f"待确认改档：{norm['target_label']} ({norm['target_policy']})"]
    if norm["requested_by"]:
        parts.append(f"来源 {norm['requested_by']}")
    if norm["reason"]:
        parts.append(f"原因 {norm['reason']}")
    return " · ".join(parts)


def activate_policy_change(call, target_policy: str) -> dict:
    """Apply a policy change strictly via the High IL approval_set_policy pipe op."""
    normalized = policy_bridge.normalize_policy(target_policy)
    try:
        reply = call("approval_set_policy", policy=normalized)
    except (OSError, ValueError, TypeError):
        return {"ok": False, "code": "coordinator_unavailable"}
    if isinstance(reply, dict) and reply.get("ok") is True and reply.get("approvalPolicy") == normalized:
        return {
            "ok": True,
            "approvalPolicy": normalized,
            "label": policy_bridge.policy_label(normalized),
        }
    code = reply.get("code") if isinstance(reply, dict) else None
    return {"ok": False, "code": str(code or "policy_change_rejected")}


def build_high_il_ops_summary(
    *,
    deployment_id: str = "",
    ledger_id: str = "",
    services_ok: bool = True,
    host_configs: dict | None = None,
    lock_holders: list[dict] | None = None,
) -> dict:
    """Build a redacted read-only ops/health card for display in the High IL window."""
    self_check = ops_engine.host_self_check(host_configs or {})
    return ops_engine.build_ops_status_card(
        deployment_id=deployment_id,
        ledger_id=ledger_id,
        services_ok=services_ok,
        host_summary=self_check,
        lock_holders=lock_holders,
    )


def format_ops_summary_line(card: dict) -> str:
    if not isinstance(card, dict) or card.get("schema") != "teamup.ops.status.v1":
        return ""
    counts = card.get("hostCounts") or {}
    ready = counts.get("ready", 0)
    total = counts.get("total", 6)
    locks = card.get("lockCount", 0)
    overall = {
        "healthy": "健康",
        "action_required": "需核查",
        "locked": "有锁占用",
        "degraded": "异常降级",
    }.get(str(card.get("overallStatus") or ""), "未知")
    return f"运行自检：{overall} · 宿主就绪 {ready}/{total} · 锁占用 {locks}"


def format_provider_switch_preview(
    req: dict,
    *,
    cc_switch_dir: Path | None = None,
    home_dir: Path | None = None,
) -> str:
    if not isinstance(req, dict):
        return ""
    if req.get("settingsDigest") and req.get("providerName") and req.get("role"):
        verified = req
    else:
        verified = cc_switch_engine.verify_switch_request_against_db(
            req, cc_switch_dir=cc_switch_dir, home_dir=home_dir
        )
        if verified is None:
            return ""
    role = str(verified.get("role") or "")
    prov = str(verified.get("providerName") or verified.get("providerId") or "")
    targets = "\n".join(str(p) for p in verified["targetFiles"])
    return f"待确认切换 {role} 配置至「{prov}」 · {verified['providerId']}\n{targets}\nSHA-256 {verified['settingsDigest']}"


def _switch_gesture_key(req: dict | None) -> tuple[str, str, str, str, str, str, tuple[str, ...]] | None:
    """Bind physical mouse approval to the exact displayed switch request payload."""
    if not isinstance(req, dict):
        return None
    req_id = str(req.get("requestId") or "").strip()
    if not req_id:
        return None
    targets = tuple(str(p) for p in (req.get("targetFiles") or []) if isinstance(p, str))
    return (
        req_id,
        str(req.get("role") or ""),
        str(req.get("appType") or ""),
        str(req.get("providerId") or ""),
        str(req.get("providerName") or ""),
        str(req.get("settingsDigest") or ""),
        targets,
    )


def decide_provider_switch(
    store: cc_switch_engine.SwitchQueueStore,
    req: dict,
    decision: str,
    *,
    cc_switch_dir: Path | None = None,
    home_dir: Path | None = None,
    require_high_il: bool = True,
    _high_il_override: bool | None = None,
) -> dict:
    """Apply or reject a queued provider switch under High IL protection."""
    req_id = str((req or {}).get("requestId") or "").strip()
    if not req_id:
        raise ValueError("missing_switch_request_id")
    if decision == "reject":
        return store.decide_pending(req_id, lambda _: {"status": "rejected", "applied": False})
    if decision != "approve":
        raise ValueError("invalid_switch_decision")
    if require_high_il and not cc_switch_engine.is_process_high_il(_high_il_override):
        raise PermissionError("provider_switch_requires_high_il")

    def apply_queued(pending):
        verified = cc_switch_engine.verify_switch_request_against_db(pending, cc_switch_dir=cc_switch_dir, home_dir=home_dir)
        if not verified or not req.get("settingsDigest") or _switch_gesture_key(req) != _switch_gesture_key(verified):
            raise ValueError("provider_config_changed_since_preview")
        receipt = cc_switch_engine.apply_provider_switch(
            verified, cc_switch_dir=cc_switch_dir, home_dir=home_dir, require_high_il=require_high_il,
            _high_il_override=_high_il_override, expected_settings_digest=verified["settingsDigest"],
        )
        return {"status": "applied", "applied": True, "backupTag": Path(receipt["backupDir"]).name}

    return store.decide_pending(req_id, apply_queued)


def bring_window_to_front(app) -> bool:
    """Safely raise and focus the confirmation window without crashing on platform denials."""
    try:
        app.deiconify()
        app.lift()
        app.attributes("-topmost", True)
        app.after(150, lambda: app.attributes("-topmost", False))
        app.focus_force()
        return True
    except Exception:
        return False


def bottom_right_geometry(
    screen_w: int,
    screen_h: int,
    width: int,
    height: int,
    *,
    margin_x: int = 24,
    margin_y: int = 64,
) -> str:
    """Return a clamped lower-right window geometry string."""
    w = max(1, int(width))
    h = max(1, int(height))
    x = max(0, int(screen_w) - w - int(margin_x))
    y = max(0, int(screen_h) - h - int(margin_y))
    return f"{w}x{h}+{x}+{y}"


class IdlePresentationController:
    """State tracker deciding whether the High IL window should show, hide, or stay put."""

    def __init__(self, *, auto_hide_when_idle: bool = False) -> None:
        self.auto_hide_when_idle = bool(auto_hide_when_idle)
        self._seen_cards: frozenset[tuple[str, str]] = frozenset()
        self._last_policy_target: str | None = None
        self._last_switch_id: str | None = None
        self._manual_pinned: bool = False

    def mark_user_restored(self) -> None:
        self._manual_pinned = True

    def mark_user_dismissed(self) -> None:
        self._manual_pinned = False

    def evaluate(
        self,
        *,
        card_keys,
        policy_target: str | None,
        challenge_active: bool,
        drawer_open: bool,
        switch_request_id: str | None = None,
    ) -> str:
        keys = frozenset(card_keys)
        norm_policy = policy_target or None
        norm_switch = switch_request_id or None
        new_arrival = (
            bool(keys - self._seen_cards)
            or bool(norm_policy and norm_policy != self._last_policy_target)
            or bool(norm_switch and norm_switch != self._last_switch_id)
        )
        self._seen_cards = keys
        self._last_policy_target = norm_policy
        self._last_switch_id = norm_switch
        if new_arrival:
            self._manual_pinned = False
            return "show"
        if (
            self.auto_hide_when_idle
            and not keys
            and norm_policy is None
            and norm_switch is None
            and not challenge_active
            and not drawer_open
            and not self._manual_pinned
        ):
            return "hide"
        return "keep"


class MouseApproval:
    def __init__(self):
        self.pressed = None

    def press(self, card_key):
        self.pressed = card_key

    def cancel(self):
        self.pressed = None

    def release(self, card_key):
        pressed = self.pressed
        self.cancel()
        return pressed is not None and pressed == card_key


def approval_details_viewed(card, visible_end: float) -> bool:
    """Require the full task draft or final summary to be viewed."""
    return not (card.get('branches') or card.get('draft') or card.get('rebind')) or visible_end >= 0.999


def validated_pending_cards(result, *, now=None):
    """Treat malformed successful replies as unavailable, never retain old cards."""
    if not isinstance(result, dict) or result.get('ok') is not True or not isinstance(result.get('requests'), list):
        raise ValueError('invalid pending response')
    cards = result['requests']
    now = time.time() if now is None else now
    seen = set()
    for card in cards:
        if not isinstance(card, dict):
            raise ValueError('invalid pending card')
        strings = ('requestId', 'displayedDigest', 'host', 'sessionDigest', 'tool', 'taskId', 'bindingGeneration', 'argsSha')
        if (any(not isinstance(card.get(k), str) or not card[k] or len(card[k]) > 256 for k in strings)
                or card['requestId'] in seen
                or type(card.get('attempt')) is not int
                or type(card.get('expiresAt')) not in (int, float)
                or not math.isfinite(card['expiresAt']) or not now < card['expiresAt'] <= now + 86400
                or not isinstance(card.get('artifacts', []), list)
                or any(not isinstance(item, dict) or not isinstance(item.get('name'), str)
                       or not isinstance(item.get('sha256'), str) for item in card.get('artifacts', []))):
            raise ValueError('invalid pending card fields')
        seen.add(card['requestId'])
    return cards


def run_window(
    call,
    *,
    manual_binding=False,
    registration_path: Path | None = None,
    require_protected_registration: bool = False,
    ops_summary: dict | None = None,
    pending_policy_request: dict | None = None,
    auto_hide_when_idle: bool = False,
    provider_switch_store: cc_switch_engine.SwitchQueueStore | None = None,
    cc_switch_dir: Path | None = None,
    home_dir: Path | None = None,
) -> int:
    import tkinter as tk
    from tkinter import ttk

    bg_page = "#F7F8FA"
    bg_card = "#FFFFFF"
    border_subtle = "#E2E8F0"
    fg_primary = "#0F172A"
    fg_muted = "#64748B"
    fg_accent = "#1D4ED8"
    bg_banner = "#FEF3C7"
    fg_banner = "#92400E"
    font_title = ("Microsoft YaHei UI", 10, "bold")
    font_body = ("Microsoft YaHei UI", 9)
    font_small = ("Microsoft YaHei UI", 8)

    compact_w, compact_h = 480, 440
    expanded_w, expanded_h = 560, 620

    app = tk.Tk()
    app.title(policy_bridge.WINDOW_TITLE)
    app.configure(bg=bg_page)
    if auto_hide_when_idle:
        app.geometry(bottom_right_geometry(app.winfo_screenwidth(), app.winfo_screenheight(), compact_w, compact_h))
    else:
        app.geometry(f"{compact_w}x{compact_h}")

    style = ttk.Style()
    if "clam" in style.theme_names():
        style.theme_use("clam")
    style.configure("Surface.TFrame", background=bg_page)
    style.configure("Card.TFrame", background=bg_card)
    style.configure("Banner.TFrame", background=bg_banner)
    style.configure("Title.TLabel", background=bg_page, foreground=fg_primary, font=font_title)
    style.configure("Muted.TLabel", background=bg_page, foreground=fg_muted, font=font_small)
    style.configure("Feedback.TLabel", background=bg_page, foreground=fg_accent, font=font_small)
    style.configure("Banner.TLabel", background=bg_banner, foreground=fg_banner, font=font_small)
    style.configure("Badge.TLabel", background="#E2E8F0", foreground=fg_primary, font=font_small, padding=(8, 2))
    style.configure("BadgeActive.TLabel", background="#DBEAFE", foreground="#1E40AF", font=font_small, padding=(8, 2))
    style.configure("Compact.TLabelframe", background=bg_page)
    style.configure("Compact.TLabelframe.Label", background=bg_page, foreground=fg_muted, font=font_small)
    style.configure("Secondary.TButton", font=font_small, padding=(8, 4))

    frame = ttk.Frame(app, padding=14, style="Surface.TFrame")
    frame.pack(expand=True, fill=tk.BOTH)

    header = ttk.Frame(frame, style="Surface.TFrame")
    header.pack(fill=tk.X)
    ttk.Label(header, text=policy_bridge.WINDOW_TITLE, style="Title.TLabel").pack(side=tk.LEFT)
    status = tk.StringVar(value="等待读取")
    status_badge = ttk.Label(header, textvariable=status, style="Badge.TLabel")
    status_badge.pack(side=tk.LEFT, padx=(8, 0))

    header_btns = ttk.Frame(header, style="Surface.TFrame")
    header_btns.pack(side=tk.RIGHT)

    feedback = tk.StringVar()
    feedback_label = ttk.Label(frame, textvariable=feedback, style="Feedback.TLabel", wraplength=440)
    feedback_label.pack(anchor=tk.W, pady=(4, 0))

    policies = {**policy_bridge.POLICY_LABELS, "default": policy_bridge.POLICY_LABELS["auto"]}
    current_policy = tk.StringVar()
    controller_pin = None
    switch_lead_label = tk.StringVar(value="主控状态待读取")

    entries = tk.Listbox(
        frame,
        height=4,
        exportselection=False,
        bg=bg_card,
        fg=fg_primary,
        selectbackground="#E2E8F0",
        selectforeground=fg_primary,
        highlightthickness=1,
        highlightbackground=border_subtle,
        relief="flat",
        font=font_small,
    )

    cards: list[dict] = []
    actions = ttk.Frame(frame, style="Surface.TFrame")
    actions.pack(side=tk.BOTTOM, fill=tk.X, pady=(10, 0))

    card_shell = tk.Frame(
        frame,
        bg=bg_card,
        highlightthickness=1,
        highlightbackground=border_subtle,
        padx=12,
        pady=10,
    )
    card_shell.pack(expand=True, fill=tk.BOTH, pady=(8, 0))

    details = ttk.Frame(card_shell, style="Card.TFrame")
    details.pack(expand=True, fill=tk.BOTH)
    body = tk.Text(
        details,
        height=9,
        wrap=tk.CHAR,
        state=tk.DISABLED,
        bg=bg_card,
        fg=fg_primary,
        relief="flat",
        borderwidth=0,
        highlightthickness=0,
        font=font_body,
    )
    body.tag_configure("idle", foreground=fg_muted)
    body.tag_configure("key", foreground=fg_muted, font=font_small)
    scroll = ttk.Scrollbar(details, orient=tk.VERTICAL, command=body.yview)
    body.configure(yscrollcommand=scroll.set)
    scroll.pack(side=tk.RIGHT, fill=tk.Y)
    body.pack(side=tk.LEFT, expand=True, fill=tk.BOTH)

    mouse = MouseApproval()
    displayed_key = None
    challenge_text = ""
    challenge_expires = 0
    start_will_queue = False
    copy = None
    active_policy_request = normalize_policy_request(pending_policy_request)
    pending_policy_var = tk.StringVar(
        value=format_policy_request_preview(active_policy_request) if active_policy_request else ""
    )
    active_switch_request: dict | None = None
    displayed_switch_key: tuple[str, str, str, str, str, str, tuple[str, ...]] | None = None
    pending_switch_var = tk.StringVar(value="")

    presenter = IdlePresentationController(auto_hide_when_idle=auto_hide_when_idle)
    drawer_open = False
    hide_timer = None
    clear_prog_timer = None
    expecting_programmatic_show = False
    ops_line = tk.StringVar(value=format_ops_summary_line(ops_summary) if isinstance(ops_summary, dict) else "")

    def _resize_and_anchor(width: int, height: int) -> None:
        if auto_hide_when_idle:
            app.geometry(bottom_right_geometry(app.winfo_screenwidth(), app.winfo_screenheight(), width, height))
        else:
            app.geometry(f"{width}x{height}")

    def cancel_hide_timer() -> None:
        nonlocal hide_timer
        if hide_timer is not None:
            try:
                app.after_cancel(hide_timer)
            except Exception:
                pass
            hide_timer = None

    def show_window_now() -> None:
        nonlocal expecting_programmatic_show, clear_prog_timer
        cancel_hide_timer()
        if clear_prog_timer is not None:
            try:
                app.after_cancel(clear_prog_timer)
            except Exception:
                pass
            clear_prog_timer = None
        expecting_programmatic_show = True
        w, h = (expanded_w, expanded_h) if drawer_open else (compact_w, compact_h)
        _resize_and_anchor(w, h)
        bring_window_to_front(app)
        clear_prog_timer = app.after(200, _clear_programmatic_flag)

    def _clear_programmatic_flag() -> None:
        nonlocal expecting_programmatic_show, clear_prog_timer
        clear_prog_timer = None
        expecting_programmatic_show = False

    def dismiss_to_taskbar() -> None:
        cancel_hide_timer()
        presenter.mark_user_dismissed()
        if auto_hide_when_idle:
            try:
                app.iconify()
            except Exception:
                pass

    def _perform_idle_hide() -> None:
        nonlocal hide_timer
        hide_timer = None
        if not auto_hide_when_idle:
            return
        if (
            not cards
            and active_policy_request is None
            and active_switch_request is None
            and not (challenge_text and challenge_expires > time.time())
            and not drawer_open
            and not presenter._manual_pinned
        ):
            try:
                app.iconify()
            except Exception:
                pass

    def apply_presentation(*, delay_ms: int = 400) -> None:
        nonlocal hide_timer
        challenge_active = bool(challenge_text and challenge_expires > time.time())
        policy_target = active_policy_request.get("target_policy") if active_policy_request else None
        switch_req_id = active_switch_request.get("requestId") if active_switch_request else None
        card_keys = {(c["requestId"], c["displayedDigest"]) for c in cards}
        action = presenter.evaluate(
            card_keys=card_keys,
            policy_target=policy_target,
            challenge_active=challenge_active,
            drawer_open=drawer_open,
            switch_request_id=switch_req_id,
        )
        if action == "show":
            show_window_now()
        elif action == "hide":
            if hide_timer is None:
                hide_timer = app.after(delay_ms, _perform_idle_hide)
        else:
            if not (not card_keys and policy_target is None and switch_req_id is None and not challenge_active and not drawer_open):
                cancel_hide_timer()

    def selected():
        indices = entries.curselection()
        return cards[indices[0]] if indices else None

    def start_button_label(card):
        approve.configure(text="批准并排队" if card and card.get("draft") and start_will_queue else "批准本次")

    def sync_entries_visibility():
        if len(cards) > 1:
            if not entries.winfo_manager():
                entries.pack(fill=tk.X, before=card_shell, pady=(8, 0))
        else:
            if entries.winfo_manager():
                entries.pack_forget()

    def sync_pending_policy_banner():
        if not manual_binding:
            return
        if active_policy_request is not None:
            if not pending_policy_bar.winfo_manager():
                pending_policy_bar.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))
        else:
            if pending_policy_bar.winfo_manager():
                pending_policy_bar.pack_forget()

    def sync_pending_switch_banner():
        if provider_switch_store is None:
            return
        if active_switch_request is not None:
            if not pending_switch_bar.winfo_manager():
                pending_switch_bar.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))
        else:
            if pending_switch_bar.winfo_manager():
                pending_switch_bar.pack_forget()

    def show(_event=None):
        nonlocal displayed_key
        card = selected()
        displayed_key = (card["requestId"], card["displayedDigest"]) if card else None
        show_challenge = card is None and challenge_text and challenge_expires > time.time()
        body.configure(state=tk.NORMAL)
        body.delete("1.0", tk.END)
        if card:
            fields = [
                ("宿主", card["host"]), ("会话摘要", card["sessionDigest"]),
                ("操作", card["tool"]), ("任务", card["taskId"]), ("尝试", card["attempt"]),
                ("绑定代次", card["bindingGeneration"]), ("参数摘要", card["argsSha"]),
                ("到期", datetime.fromtimestamp(card["expiresAt"]).strftime("%H:%M:%S")),
            ]
            if card.get("runNo") is not None:
                fields += [("交回批次", card["runNo"]), ("领取回执", card["claimReceiptId"])]
            if card["tool"] == "accept_task" and card.get("deploymentId"):
                from trisession.snapshot import _public_ref
                fields.insert(4, ("看板任务号", _public_ref("TASK", card["taskId"])))
            if card.get("deploymentId") and card.get("ledgerId"):
                fields += [("部署", card["deploymentId"]), ("账本", card["ledgerId"])]
            if card.get("controlGeneration") is not None and card.get("signerFingerprint"):
                fields += [("主控代次", card["controlGeneration"]), ("签发公钥摘要", card["signerFingerprint"])]
            if card.get("blueprintDigest") and not card.get("draft"):
                fields.append(("执行蓝图摘要", card["blueprintDigest"]))
            if card.get("leadRole") and not card.get("draft"):
                fields.append(("主控", card["leadRole"]))
                if card.get("controlGeneration") is not None and not card.get("signerFingerprint"):
                    fields.append(("主控代次", card["controlGeneration"]))
            if card.get("readOnlyRoles"):
                fields.append(("只读审查", "、".join(card["readOnlyRoles"])))
            if card.get("hostCompletion") == "not_verified":
                fields.append(("宿主完成", "未核实"))
            if card.get("rebind"):
                change = card["rebind"]
                fields.extend((("执行端", change["role"]), ("旧会话", change["oldSession"]),
                               ("新会话", change["newSession"]), ("新代次", change["newGeneration"])))
            if card.get("draft"):
                draft = card["draft"]
                policy = card.get("approvalPolicy", "default")
                task_kind_label = (
                    "多端独立比稿（独占白名单受保护）"
                    if draft.get("taskKind") == "bakeoff"
                    else "标准协作"
                )
                fields.extend((("任务标题", draft["title"]), ("任务范围", draft["scope"]),
                               ("任务类型", task_kind_label),
                               ("审批策略", policies.get(policy, "待验证")),
                               ("起跑", "已有任务或排队项时，本单按批准顺序入队。"),
                               ("预授权", "各执行端仅限当前任务的第一次领取和交回。终验另行批准。"),
                               ("宿主证据", "本单已配对的登记证据可使用预授权。"
                                if policy in ("auto", "turbo") else "原会话只有登记证据时另请人工批准。")))
                if "requestArgs" in card:
                    fields.extend((("主控", draft.get("leadRole", "codex")), ("主控代次", card["controlGeneration"]),
                                   ("展示卡摘要", card["displayedDigest"])))
                    if "projectId" in draft:
                        fields.append(("项目", draft["projectId"]))
                    if "blueprintDigest" in draft:
                        workflow = draft["workflow"]
                        fields.extend((("行动方案", draft["blueprintId"]), ("版本", draft["revision"]),
                                       ("蓝图摘要", draft["blueprintDigest"]),
                                       ("策略", workflow["strategyId"]), ("复杂度", workflow["complexityTier"]),
                                       ("启用闸门", "、".join(str(i) for i in range(1, 5) if workflow["gates"][f"gate{i}"])),
                                       ("最多返工轮次", workflow["maxReviewRounds"])))
                    if draft.get("modelOverrides"):
                        fields.append(("按单模型", "、".join(f"{role} · {model}" for role, model in draft["modelOverrides"].items())))
                for step in draft["plan"]:
                    ep = step.get("exclusive_paths") or []
                    role_desc = (
                        f"{step['task_role']} [白名单: {', '.join(ep)}]"
                        if ep
                        else step["task_role"]
                    )
                    label = step["participant"]
                    if label == "codex" and card.get("codexWorker") is True:
                        label = "Codex · 独立工作树执行"
                    elif step.get("write_scope") == "scope:readonly":
                        label += " · 只读审查"
                    fields.append((label, role_desc))
                if card.get("baseCommit"):
                    fields.append(("Git 基线", card["baseCommit"]))
            for idx, (label, value) in enumerate(fields):
                if idx > 0:
                    body.insert(tk.END, "\n")
                body.insert(tk.END, f"{label}  ", "key")
                body.insert(tk.END, f"{value}")
            for item in card.get("artifacts", []):
                label = '主控分支' if item['name'] == card.get('leadRole', 'codex') and not item['sha256'] else '工件'
                body.insert(tk.END, f"\n{label}  ", "key")
                body.insert(tk.END, f"{item['name']}  {item['sha256']}")
                if item.get("attempt") is not None:
                    body.insert(tk.END, f"  尝试 {item['attempt']}")
                if item.get("commit"):
                    body.insert(tk.END, f"\n  commit  {item['commit']}")
                mode = {"policy_preauthorized": "任务预授权", "human_confirmed": "人工确认",
                        "mixed": "任务预授权和人工确认"}.get(item.get("approvalMode"))
                if item.get("executionOrigin") == "headless_cli":
                    body.insert(tk.END, "\n  " + "\u6765\u6e90  CLI")
                if mode:
                    body.insert(tk.END, f"\n  授权  {mode}")
                if item.get("handback"):
                    body.insert(tk.END, f"\n  交回  {item['handback']}  评审  {item.get('review', '')}")
        elif show_challenge:
            body.insert(tk.END, challenge_text)
        else:
            body.insert(tk.END, "当前无待确认请求，有新任务或关键操作时将自动弹出。", "idle")
        body.configure(state=tk.DISABLED)
        if copy is not None:
            copy.configure(state=tk.NORMAL if show_challenge else tk.DISABLED)
        reject.configure(state=tk.NORMAL if card else tk.DISABLED)
        start_button_label(card)
        approve.configure(
            relief="flat",
            background=fg_primary if card else "#E2E8F0",
            foreground="#FFFFFF" if card else "#94A3B8",
            cursor="hand2" if card else "",
        )

    def refresh(*, hide_delay_ms: int = 400):
        nonlocal start_will_queue, active_policy_request, active_switch_request, displayed_switch_key
        nonlocal controller_pin
        controller_pin = None
        switch_lead_label.set("主控状态待读取")
        if provider_switch_store is not None:
            try:
                pending_sw = provider_switch_store.list_items(status="pending_approval")
                verified_sw = None
                for cand in pending_sw:
                    verified_sw = cc_switch_engine.verify_switch_request_against_db(
                        cand, cc_switch_dir=cc_switch_dir, home_dir=home_dir,
                    )
                    if verified_sw is not None:
                        break
                active_switch_request = verified_sw
                if pending_sw and verified_sw is None:
                    feedback.set("配置切换请求未通过 cc-switch 数据库校验。")
            except Exception:
                active_switch_request = None
            new_switch_key = _switch_gesture_key(active_switch_request)
            if new_switch_key != displayed_switch_key:
                switch_mouse.cancel()
                displayed_switch_key = new_switch_key
            pending_switch_var.set(
                format_provider_switch_preview(active_switch_request) if active_switch_request else ""
            )
            sync_pending_switch_banner()
        try:
            result = call("approval_pending")
            if isinstance(result, dict) and result.get("ok") is True:
                updated = validated_pending_cards(result)
                controller = result.get("controller")
                if (manual_binding and isinstance(controller, dict) and controller.get("role") in LEAD_CONTROLLERS
                        and type(controller.get("generation")) is int and controller["generation"] > 0):
                    controller_pin = (controller["role"], controller["generation"])
                    switch_lead_label.set(f"当前主控 {controller_pin[0]} · 代次 {controller_pin[1]}")
                start_will_queue = result.get("startWillQueue") is True
                if updated:
                    status.set(f"待确认 {len(updated)} 项")
                    status_badge.configure(style="BadgeActive.TLabel")
                else:
                    status.set("空闲待命" if auto_hide_when_idle else "待确认 0 项")
                    status_badge.configure(style="Badge.TLabel")
                if isinstance(result.get("opsSummary"), dict):
                    line = format_ops_summary_line(result["opsSummary"])
                    if line:
                        ops_line.set(line)
                        if not ops_label.winfo_manager():
                            if manual_binding:
                                ops_label.pack(anchor=tk.W, before=policy_controls, pady=(0, 4))
                            else:
                                ops_label.pack(anchor=tk.W, before=card_shell, pady=(4, 0))
                if "pendingPolicyRequest" in result:
                    try:
                        active_policy_request = normalize_policy_request(result.get("pendingPolicyRequest"))
                    except ValueError:
                        active_policy_request = None
                    pending_policy_var.set(
                        format_policy_request_preview(active_policy_request) if active_policy_request else ""
                    )
                if manual_binding:
                    current_policy.set("当前 " + policies.get(result.get("approvalPolicy"), "待验证"))
                    sync_pending_policy_banner()
                if updated == cards:
                    start_button_label(selected())
                    if challenge_text and challenge_expires <= time.time() and selected() is None:
                        show()
                    apply_presentation(delay_ms=hide_delay_ms)
                    return
                previous = selected()
                previous_key = (previous['requestId'], previous['displayedDigest']) if previous else None
                previous_scroll = body.yview()[0]
                mouse.cancel()
                cards[:] = updated
                entries.delete(0, tk.END)
                for card in cards:
                    entries.insert(tk.END, f"{card['taskId']}  ·  {card['tool']}  ·  a{card['attempt']}")
                selected_match = False
                for index, card in enumerate(cards):
                    if (card['requestId'], card['displayedDigest']) == previous_key:
                        entries.selection_set(index)
                        selected_match = True
                        break
                if not selected_match and cards:
                    entries.selection_set(0)
                sync_entries_visibility()
                show()
                if previous_key and displayed_key == previous_key:
                    body.yview_moveto(previous_scroll)
                apply_presentation(delay_ms=hide_delay_ms)
            else:
                status.set("无法读取待审卡")
                status_badge.configure(style="Badge.TLabel")
                cards.clear()
                entries.delete(0, tk.END)
                sync_entries_visibility()
                mouse.cancel()
                show()
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            status.set("无法验证或连接协调器")
            status_badge.configure(style="Badge.TLabel")
            cards.clear()
            entries.delete(0, tk.END)
            sync_entries_visibility()
            mouse.cancel()
            show()

    def decide(decision: str):
        card = selected()
        if card is None:
            return
        if decision == "approve" and not approval_details_viewed(card, body.yview()[1]):
            feedback.set("请先滚动查看完整审批内容")
            return
        binding = {"request_id": card["requestId"], "displayed_digest": card["displayedDigest"]}
        try:
            result = call("approval_decide", **binding, decision=decision)
        except (OSError, ValueError):
            try:
                result = call("approval_decide", **binding, decision="status")
            except (OSError, ValueError):
                feedback.set("审批结果未知")
                return
        refresh(hide_delay_ms=1800)
        if result.get("code") == "rebind_native_target_unverified":
            feedback.set("当前无法核验目标会话空闲，请核对宿主后重试批准")
            return
        if result.get("state") == "queued":
            position = result.get("position")
            feedback.set(f"已批准并排队 · 第 {position} 位" if type(position) is int and position > 0
                         else "已批准并排队")
            return
        feedback.set({"approved": "已批准，等待该次调用领取凭证",
                      "issued": "该次调用已领取凭证", "rejected": "本次已拒绝",
                      "stale": "排队授权已失效，请重新核对并提交草案",
                      "committed": ("已完成会话换绑" if card.get("rebind") else "已建单并确认计划"
                                    if card.get("draft") else "本次操作已记账，请在原会话查回执"),
                      "needs_verification": "结果待核，请在原会话查同一请求"}.get(
            result.get("state"), "审批未生效，请核对最新待审卡"))

    ttk.Button(actions, text="刷新", style="Secondary.TButton", command=refresh).pack(side=tk.LEFT)
    reject = ttk.Button(actions, text="拒绝", style="Secondary.TButton", command=lambda: decide("reject"))
    reject.pack(side=tk.RIGHT, padx=(8, 0))
    # A label has no built-in keyboard approval or button command.
    approve = tk.Label(actions, text="批准本次", padx=18, pady=7,
                       borderwidth=0, takefocus=False, highlightthickness=0, font=font_body)
    approve.pack(side=tk.RIGHT)

    if auto_hide_when_idle:
        ttk.Button(header_btns, text="收起", style="Secondary.TButton", command=dismiss_to_taskbar).pack(side=tk.RIGHT)
        app.protocol("WM_DELETE_WINDOW", dismiss_to_taskbar)

    if provider_switch_store is not None:
        pending_switch_bar = ttk.Frame(frame, padding=(10, 6), style="Banner.TFrame")
        ttk.Label(pending_switch_bar, textvariable=pending_switch_var, style="Banner.TLabel", wraplength=280).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        switch_mouse = MouseApproval()
        reject_switch_btn = ttk.Button(
            pending_switch_bar,
            text="拒绝",
            style="Secondary.TButton",
            command=lambda: _reject_pending_switch(),
        )
        reject_switch_btn.pack(side=tk.RIGHT, padx=(4, 0))
        apply_switch_btn = tk.Label(
            pending_switch_bar,
            text="确认切号",
            relief="flat",
            padx=10,
            pady=4,
            bg="#D97706",
            fg="#FFFFFF",
            font=font_small,
            takefocus=False,
            cursor="hand2",
        )
        apply_switch_btn.pack(side=tk.RIGHT)

        def _reject_pending_switch():
            nonlocal active_switch_request, displayed_switch_key
            req = active_switch_request
            if not req:
                return
            switch_mouse.cancel()
            decide_provider_switch(provider_switch_store, req, "reject")
            active_switch_request = None
            displayed_switch_key = None
            pending_switch_var.set("")
            sync_pending_switch_banner()
            feedback.set("已拒绝配置切换申请。")
            apply_presentation(delay_ms=1800)

        def confirm_pending_switch(event):
            nonlocal active_switch_request, displayed_switch_key
            inside = 0 <= event.x < apply_switch_btn.winfo_width() and 0 <= event.y < apply_switch_btn.winfo_height()
            req = active_switch_request
            release_key = _switch_gesture_key(req)
            if not (inside and release_key is not None and release_key == displayed_switch_key and switch_mouse.release(release_key)):
                switch_mouse.cancel()
                return
            try:
                res = decide_provider_switch(
                    provider_switch_store, req, "approve",
                    cc_switch_dir=cc_switch_dir, home_dir=home_dir, require_high_il=True,
                )
                feedback.set(f"已物理确认切换 {req.get('role')} -> {req.get('providerName')}（已备份）。" if res.get("applied") else "切换未生效。")
            except PermissionError:
                feedback.set("配置切换需要 High IL 确认窗权限。")
            except Exception as exc:
                safe_err = re.sub(r"[\r\n\t]+", " ", ops_engine._redact_text(str(exc))).strip()[:160]
                feedback.set(f"切换失败：{safe_err or type(exc).__name__}")
            active_switch_request = None
            displayed_switch_key = None
            pending_switch_var.set("")
            sync_pending_switch_banner()
            apply_presentation(delay_ms=1800)

        def _press_pending_switch(_event):
            key = _switch_gesture_key(active_switch_request)
            switch_mouse.press(key if (key is not None and key == displayed_switch_key) else None)

        apply_switch_btn.bind("<ButtonPress-1>", _press_pending_switch)
        apply_switch_btn.bind("<ButtonRelease-1>", confirm_pending_switch)
        apply_switch_btn.bind("<Leave>", lambda _event: switch_mouse.cancel())
        app.bind("<FocusOut>", lambda _event: switch_mouse.cancel(), add="+")
        app.bind("<Unmap>", lambda _event: switch_mouse.cancel(), add="+")

    if manual_binding:
        pending_policy_bar = ttk.Frame(frame, padding=(10, 6), style="Banner.TFrame")
        ttk.Label(pending_policy_bar, textvariable=pending_policy_var, style="Banner.TLabel", wraplength=320).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        apply_req_mouse = MouseApproval()
        apply_req_btn = tk.Label(
            pending_policy_bar,
            text="确认切换档位",
            relief="flat",
            padx=10,
            pady=4,
            bg="#D97706",
            fg="#FFFFFF",
            font=font_small,
            takefocus=False,
            cursor="hand2",
        )
        apply_req_btn.pack(side=tk.RIGHT)

        def confirm_pending_policy(event):
            nonlocal active_policy_request
            inside = 0 <= event.x < apply_req_btn.winfo_width() and 0 <= event.y < apply_req_btn.winfo_height()
            req = active_policy_request
            target = req["target_policy"] if req else None
            if not apply_req_mouse.release(target if inside and target else None):
                return
            reply = activate_policy_change(call, target)
            if reply.get("ok") is True:
                current_policy.set("当前 " + policies[reply["approvalPolicy"]])
                active_policy_request = None
                pending_policy_var.set("")
                sync_pending_policy_banner()
                feedback.set("已物理确认档位变更，适用于随后提出的新任务。")
                apply_presentation(delay_ms=1800)
            elif reply.get("code") == "coordinator_unavailable":
                feedback.set("无法验证或连接协调器")
            else:
                feedback.set("待确认档位切换未生效")

        apply_req_btn.bind(
            "<ButtonPress-1>",
            lambda _event: apply_req_mouse.press(active_policy_request["target_policy"] if active_policy_request else None),
        )
        apply_req_btn.bind("<ButtonRelease-1>", confirm_pending_policy)
        apply_req_btn.bind("<Leave>", lambda _event: apply_req_mouse.cancel())

        admin_drawer = ttk.Frame(frame, style="Surface.TFrame", padding=(0, 8, 0, 0))
        ops_label = ttk.Label(admin_drawer, textvariable=ops_line, style="Muted.TLabel")
        lead_controls = ttk.Frame(admin_drawer, style="Surface.TFrame")
        lead_controls.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(lead_controls, textvariable=switch_lead_label, style="Muted.TLabel").pack(side=tk.LEFT)
        lead_mouse = MouseApproval()
        lead_button = tk.Label(lead_controls, text="切换主控", cursor="hand2", takefocus=False,
                               padx=8, pady=3, bg="#E2E8F0", fg=fg_primary, font=font_small)
        lead_button.pack(side=tk.RIGHT)

        def switch_lead(event):
            from tkinter import messagebox

            pin = controller_pin
            inside = 0 <= event.x < lead_button.winfo_width() and 0 <= event.y < lead_button.winfo_height()
            if not pin or not lead_mouse.release(pin if inside else None):
                return
            current, generation = pin
            target = next(role for role in LEAD_CONTROLLERS if role != current)
            if not messagebox.askyesno("切换主控", f"将主控从 {current}（第 {generation} 代）切换为 {target}？"
                                       "旧代次的起跑批准将失效。", parent=app, default="no"):
                return
            if controller_pin != pin:
                feedback.set("主控代次已变化，请核对后重试。")
                return
            try:
                reply = call("approval_switch_controller", expected_role=current, expected_generation=generation,
                             new_role=target)
                feedback.set("已切换主控，请重新提交任务草案。" if reply.get("ok") is True else "切换未生效，请核对当前任务和绑定。")
            except (OSError, ValueError):
                feedback.set("切换结果未知，请核对当前主控。")
            refresh()

        lead_button.bind("<ButtonPress-1>", lambda _event: lead_mouse.press(controller_pin))
        lead_button.bind("<ButtonRelease-1>", switch_lead)
        lead_button.bind("<Leave>", lambda _event: lead_mouse.cancel())
        app.bind("<FocusOut>", lambda _event: lead_mouse.cancel(), add="+")
        app.bind("<Unmap>", lambda _event: lead_mouse.cancel(), add="+")

        policy_controls = ttk.LabelFrame(admin_drawer, text="审批档位", style="Compact.TLabelframe", padding=6)
        policy_controls.pack(fill=tk.X, pady=(0, 6))
        if ops_line.get():
            ops_label.pack(anchor=tk.W, before=policy_controls, pady=(0, 4))
        ttk.Label(policy_controls, textvariable=current_policy, style="Muted.TLabel").pack(side=tk.LEFT, padx=(0, 8))
        policy_mouse = MouseApproval()

        def set_policy(event, policy, widget):
            inside = 0 <= event.x < widget.winfo_width() and 0 <= event.y < widget.winfo_height()
            if not policy_mouse.release(policy if inside else None):
                return
            reply = activate_policy_change(call, policy)
            if reply.get("ok") is True:
                current_policy.set("当前 " + policies[reply["approvalPolicy"]])
                feedback.set("策略已保存，适用于随后提出的新任务。")
            elif reply.get("code") == "coordinator_unavailable":
                feedback.set("无法验证或连接协调器")
            else:
                feedback.set("当前审批策略未修改")

        for policy, title in policy_bridge.POLICY_LABELS.items():
            label = tk.Label(
                policy_controls,
                text=title,
                relief="flat",
                padx=8,
                pady=3,
                bg="#E2E8F0",
                fg=fg_primary,
                font=font_small,
                takefocus=False,
                cursor="hand2",
            )
            label.pack(side=tk.LEFT, padx=(0, 4))
            label.bind("<ButtonPress-1>", lambda _event, p=policy: policy_mouse.press(p))
            label.bind("<ButtonRelease-1>", lambda event, p=policy, widget=label: set_policy(event, p, widget))
            label.bind("<Leave>", lambda _event: policy_mouse.cancel())

        app.bind("<FocusOut>", lambda _event: (policy_mouse.cancel(), apply_req_mouse.cancel()), add="+")
        app.bind("<Unmap>", lambda _event: (policy_mouse.cancel(), apply_req_mouse.cancel()), add="+")

        def issue_binding_challenge(role, name, *, rebind=False):
            nonlocal challenge_text, challenge_expires
            mouse.cancel()
            entries.selection_clear(0, tk.END)
            try:
                if rebind:
                    reply = call("rebind_session", role=role)
                    result = reply
                    expected_state = "challenged"
                else:
                    reply = call("shared_pilot_step", step_id="bind-" + uuid4().hex, task_id="",
                                 action="issue_binding_challenge", payload={"role": role})
                    result = reply.get("result") or {}
                    expected_state = "committed"
                    if result.get("action") != "issue_binding_challenge":
                        result = {}
                value, expires = result.get("challenge"), result.get("expiresAt")
                if (reply.get("ok") is True and reply.get("state") == expected_state
                        and result.get("role") == role
                        and isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)
                        and type(expires) in (int, float) and math.isfinite(expires) and time.time() < expires):
                    argument = "teamup_rebind_challenge" if rebind else "teamup_binding_challenge"
                    challenge_text = json.dumps({argument: value}, separators=(",", ":"))
                    challenge_expires = expires
                    where = "干净的新会话" if rebind else "已登记的原会话"
                    feedback.set(f"{name} · 请在{where}调用一次 trisession_list_tasks")
                else:
                    reason = {"binding_already_verified": "绑定仍有效", "binding_challenge_active": "已有未过期的挑战",
                              "rebind_write_locked": "仍有未确认停写的尝试",
                              "rebind_active_attempt": "任务已有尝试，请先完成或确认取消",
                              "rebind_in_progress": "已有未过期的换绑请求",
                              "binding_challenge_write_locked": "仍有写入尝试，暂不能续验"}.get(
                                  reply.get("code"), "未能签发挑战")
                    feedback.set(f"{name} · {reason}")
            except (OSError, ValueError, TypeError, AttributeError, OverflowError):
                feedback.set("无法验证或连接协调器")
            show()

        def copy_challenge():
            if selected() is None and challenge_text and challenge_expires > time.time():
                app.clipboard_clear()
                app.clipboard_append(challenge_text)

        binding_controls = ttk.LabelFrame(admin_drawer, text="绑定手动端", style="Compact.TLabelframe", padding=6)
        binding_controls.pack(fill=tk.X, pady=(0, 6))
        rebind_controls = ttk.LabelFrame(admin_drawer, text="更换会话", style="Compact.TLabelframe", padding=6)
        rebind_controls.pack(fill=tk.X)
        rebind_manual_row = ttk.Frame(rebind_controls, style="Surface.TFrame")
        rebind_manual_row.pack(fill=tk.X, pady=(0, 4))
        rebind_native_row = ttk.Frame(rebind_controls, style="Surface.TFrame")
        rebind_native_row.pack(fill=tk.X)
        for role, name in (("kimiwork", "Kimi Work"), ("kimicode", "Kimi Code"), ("antigravity", "Antigravity")):
            ttk.Button(binding_controls, text=name, style="Secondary.TButton",
                       command=lambda r=role, n=name: issue_binding_challenge(r, n)).pack(side=tk.LEFT, padx=(0, 4))
            ttk.Button(rebind_manual_row, text=name, style="Secondary.TButton",
                       command=lambda r=role, n=name: issue_binding_challenge(r, n, rebind=True)).pack(side=tk.LEFT, padx=(0, 4))

        def request_native_rebind(role, name):
            mouse.cancel()
            entries.selection_clear(0, tk.END)
            session = native_target.get().strip()
            if not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", session):
                feedback.set("请输入有效的会话 ID")
                return
            try:
                reply = call("rebind_session", role=role, target_id=session)
                if reply.get("ok") and reply.get("state") == "challenged":
                    feedback.set(f"等待 {name} 核对空闲会话")
                elif reply.get("ok") and reply.get("state") == "pending":
                    feedback.set(f"{name} 已核对，等待批准")
                else:
                    reason = {"rebind_write_locked": "仍有未确认停写的尝试",
                              "rebind_active_attempt": "请先完成或安全取消在途任务",
                              "rebind_native_target_unverified": "无法核对工作区内的空闲会话",
                              "rebind_in_progress": "已有未过期的换绑请求"}.get(reply.get("code"), "无法发起换绑")
                    feedback.set(f"{name} · {reason}")
            except (OSError, ValueError, TypeError, AttributeError):
                feedback.set("无法验证或连接协调器")
            show()

        ttk.Label(rebind_native_row, text="会话 ID", style="Muted.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        native_target = ttk.Entry(rebind_native_row, width=22)
        native_target.pack(side=tk.LEFT, padx=(0, 4))
        for role, name in (("dsh", "DSH"), ("opencode", "OpenCode")):
            ttk.Button(rebind_native_row, text=name, style="Secondary.TButton",
                       command=lambda r=role, n=name: request_native_rebind(r, n)).pack(side=tk.LEFT, padx=(0, 4))
        copy = ttk.Button(actions, text="复制参数", style="Secondary.TButton", command=copy_challenge, state=tk.DISABLED)
        copy.pack(side=tk.LEFT, padx=(6, 0))

        def toggle_drawer():
            nonlocal drawer_open
            drawer_open = not drawer_open
            if drawer_open:
                cancel_hide_timer()
                drawer_btn.configure(text="收起管理 ▴")
                admin_drawer.pack(side=tk.BOTTOM, fill=tk.X)
                _resize_and_anchor(expanded_w, expanded_h)
            else:
                drawer_btn.configure(text="更多管理 ▾")
                admin_drawer.pack_forget()
                _resize_and_anchor(compact_w, compact_h)
                apply_presentation(delay_ms=400)

        drawer_btn = ttk.Button(header_btns, text="更多管理 ▾", style="Secondary.TButton", command=toggle_drawer)
        drawer_btn.pack(side=tk.RIGHT, padx=(0, 6) if auto_hide_when_idle else 0)
        sync_pending_policy_banner()
    else:
        ops_label = ttk.Label(frame, textvariable=ops_line, style="Muted.TLabel")
        if ops_line.get():
            ops_label.pack(anchor=tk.W, before=card_shell, pady=(4, 0))

    def card_key():
        card = selected()
        if card and (card["requestId"], card["displayedDigest"]) == displayed_key:
            return displayed_key
        return None

    def on_release(event):
        inside = 0 <= event.x < approve.winfo_width() and 0 <= event.y < approve.winfo_height()
        if mouse.release(card_key() if inside else None):
            decide("approve")

    approve.bind("<ButtonPress-1>", lambda _event: mouse.press(card_key()))
    approve.bind("<ButtonRelease-1>", on_release)
    approve.bind("<Leave>", lambda _event: mouse.cancel())
    approve.bind("<KeyPress>", lambda _event: "break")
    app.bind("<FocusOut>", lambda _event: mouse.cancel(), add="+")
    app.bind("<Unmap>", lambda _event: mouse.cancel(), add="+")
    if auto_hide_when_idle:
        def _on_map(_event=None):
            if _event is not None and _event.widget is not app:
                return
            if not expecting_programmatic_show and presenter._seen_cards is not None:
                try:
                    if app.state() == "normal":
                        cancel_hide_timer()
                        presenter.mark_user_restored()
                except Exception:
                    pass
        app.bind("<Map>", _on_map, add="+")

    entries.bind("<<ListboxSelect>>", show)

    def poll():
        refresh()
        app.after(1500, poll)

    def _handle_focus_event(_event=None):
        presenter.mark_user_restored()
        show_window_now()

    app.bind("<<TeamUpFocus>>", _handle_focus_event, add="+")
    entries.focus_set()
    app.update_idletasks()
    published_registration = None
    if registration_path is not None and os.name == "nt":
        try:
            reg = build_window_registration(
                hwnd=_top_level_hwnd(app),
                title=policy_bridge.WINDOW_TITLE,
                registration_path=registration_path,
            )
            published_registration = write_window_registration(
                reg,
                registration_path,
                require_protected=require_protected_registration,
            )
        except (OSError, ValueError, PermissionError):
            pass
    expecting_programmatic_show = True
    poll()
    app.after(200, _clear_programmatic_flag)
    try:
        app.mainloop()
    finally:
        clear_window_registration(published_registration)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
