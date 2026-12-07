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
import queue
import re
import struct
import sys
import tempfile
import threading
import time
from uuid import uuid4

INSTALL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(INSTALL_ROOT / "src"))
from trisession import cc_switch_engine, ops_engine, policy_bridge  # noqa: E402
from trisession.shared_task_start import DRAFT_OPTIONS, LEAD_CONTROLLERS, frozen_execution_modes  # noqa: E402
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
    sw_lead = commands.add_parser("switch-lead")
    sw_lead.add_argument("--expected-role", required=True)
    sw_lead.add_argument("--expected-generation", type=int, required=True)
    sw_lead.add_argument("--new-role", required=True)
    rebind_cmd = commands.add_parser("rebind")
    rebind_cmd.add_argument("--role", required=True)
    rebind_cmd.add_argument("--target-id", default=None)
    bind_ch_cmd = commands.add_parser("bind-challenge")
    bind_ch_cmd.add_argument("--role", required=True)
    pol_cmd = commands.add_parser("policy")
    pol_cmd.add_argument("--set", dest="target_policy", required=True)
    commands.add_parser("ops")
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
            timeout_sec=(120.0 if op == "approval_decide" and values.get("decision") == "approve"
                         and str(values.get("request_id", "")).startswith("start-")
                         else min(3.0, descriptor["pipe_io_timeout_sec"])),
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
    if args.command == "switch-lead":
        result = call(
            "approval_switch_controller",
            expected_role=args.expected_role,
            expected_generation=args.expected_generation,
            new_role=args.new_role,
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 2
    if args.command == "rebind":
        payload = {"role": args.role}
        if args.target_id:
            payload["target_id"] = args.target_id
        result = call("rebind_session", **payload)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 2
    if args.command == "bind-challenge":
        result = call(
            "shared_pilot_step",
            step_id="bind-" + uuid4().hex,
            task_id="",
            action="issue_binding_challenge",
            payload={"role": args.role},
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 2
    if args.command == "policy":
        result = activate_policy_change(call, args.target_policy)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 2
    if args.command == "ops":
        state = ops_engine.probe_local_ops_state()
        print(json.dumps(state, ensure_ascii=False))
        return 0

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
    if args.same_desktop_high and dep_id.startswith("DEP-SIX-PROD-"):
        from trisession.cli_trust import publish_windowsapps_proof

        try:
            publish_windowsapps_proof(args.config_dir, set_owner=_set_registration_owner)
        except (OSError, TypeError, ValueError):
            print("WindowsApps proof unavailable; other approvals remain available.", file=sys.stderr)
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


_CHIME_LOCK = threading.Lock()
_CHIME_WAV_CACHE: bytes | None = None


def _build_arrival_chime_wav() -> bytes:
    """Synthesize a crisp ascending two-note bell chime (A5 -> D6) as in-memory 16-bit PCM WAV."""
    sample_rate = 22050
    total_samples = int(sample_rate * 0.42)
    notes = ((0.0, 0.19, 880.0), (0.13, 0.29, 1174.66))
    samples: list[int] = []
    two_pi = 2.0 * math.pi
    for idx in range(total_samples):
        t = idx / sample_rate
        mixed = 0.0
        for start_s, dur_s, freq in notes:
            rel = t - start_s
            if 0.0 <= rel < dur_s:
                attack = min(1.0, rel / 0.005)
                decay = math.exp(-rel * 11.0)
                tail = min(1.0, (dur_s - rel) / 0.015)
                wave = 0.78 * math.sin(two_pi * freq * rel) + 0.22 * math.sin(two_pi * (freq * 2.0) * rel)
                mixed += attack * decay * tail * wave
        clamped = max(-1.0, min(1.0, mixed))
        samples.append(int(clamped * 16000))
    pcm = struct.pack(f"<{len(samples)}h", *samples)
    data_size = len(pcm)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        sample_rate * 2,
        2,
        16,
        b"data",
        data_size,
    )
    return header + pcm


def _play_arrival_chime_sync(wav_bytes: bytes) -> None:
    try:
        import winsound
    except ImportError:
        return
    try:
        winsound.PlaySound(wav_bytes, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
        return
    except (RuntimeError, OSError):
        pass
    try:
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except (RuntimeError, OSError):
        pass


def play_arrival_chime() -> bool:
    """Play a single non-blocking double-tone alert on new approval arrival (Windows only)."""
    if os.name != "nt":
        return False
    if os.environ.get("TEAMUP_DISABLE_SOUND", "").strip().lower() in ("1", "true", "yes"):
        return False
    if not _CHIME_LOCK.acquire(blocking=False):
        return False
    try:
        global _CHIME_WAV_CACHE
        if _CHIME_WAV_CACHE is None:
            _CHIME_WAV_CACHE = _build_arrival_chime_wav()
        wav = _CHIME_WAV_CACHE

        def _worker() -> None:
            try:
                _play_arrival_chime_sync(wav)
            except Exception:
                pass
            finally:
                _CHIME_LOCK.release()

        threading.Thread(target=_worker, name="teamup-approval-chime", daemon=True).start()
        return True
    except Exception:
        _CHIME_LOCK.release()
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


def right_middle_geometry(
    screen_w: int,
    screen_h: int,
    width: int,
    height: int,
    *,
    margin_x: int = 28,
    margin_y: int = 36,
    origin_x: int = 0,
    origin_y: int = 0,
) -> str:
    """Position a window relative to the primary desktop work area."""
    sw = max(1, int(screen_w))
    sh = max(1, int(screen_h))
    mx = max(0, int(margin_x))
    my = max(0, int(margin_y))
    w = max(1, min(int(width), max(1, sw - mx * 2)))
    h = max(1, min(int(height), max(1, sh - my * 2)))
    x = max(0, sw - w - mx)
    y = max(my, (sh - h) // 2)
    if y + h > sh - my:
        y = max(0, sh - h - my)
    return f"{w}x{h}+{origin_x + x}+{origin_y + y}"


def _primary_work_area(screen_width: int, screen_height: int) -> tuple[int, int, int, int]:
    if os.name == "nt":
        try:
            work = wintypes.RECT()
            get_work_area = ctypes.WinDLL("user32", use_last_error=True).SystemParametersInfoW
            get_work_area.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
            get_work_area.restype = wintypes.BOOL
            if (get_work_area(0x0030, 0, ctypes.byref(work), 0)  # SPI_GETWORKAREA
                    and 0 <= work.left < work.right and 0 <= work.top < work.bottom):
                return work.left, work.top, work.right - work.left, work.bottom - work.top
        except (OSError, AttributeError, ctypes.ArgumentError):
            pass
    return 0, 0, screen_width, screen_height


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


def enable_win32_dpi_v2() -> bool:
    """Enable Per-Monitor DPI Awareness V2 prior to creating the first Tk HWND."""
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        set_ctx = getattr(user32, "SetProcessDpiAwarenessContext", None)
        if set_ctx is not None:
            set_ctx.argtypes = [ctypes.c_void_p]
            set_ctx.restype = wintypes.BOOL
            if set_ctx(ctypes.c_void_p(-4)):
                return True
        aware = getattr(user32, "SetProcessDPIAware", None)
        if aware is not None:
            aware.restype = wintypes.BOOL
            return bool(aware())
    except (OSError, AttributeError, ctypes.ArgumentError):
        pass
    return False


def apply_win11_dwm(hwnd: int, *, dark_caption: bool = False) -> bool:
    """Apply subtle Windows 11 DWM rounded corners and caption styling with safe fallback."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        set_attr = getattr(dwmapi, "DwmSetWindowAttribute", None)
        if set_attr is None:
            return False
        set_attr.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        set_attr.restype = ctypes.c_long
        applied = False
        corner_pref = ctypes.c_int(2)  # DWMWCP_ROUND
        if set_attr(wintypes.HWND(hwnd), 33, ctypes.byref(corner_pref), ctypes.sizeof(corner_pref)) == 0:
            applied = True
        caption_color = ctypes.c_int(0x001E140F if dark_caption else 0x00FAF8F7)  # COLORREF 0x00BBGGRR
        set_attr(wintypes.HWND(hwnd), 35, ctypes.byref(caption_color), ctypes.sizeof(caption_color))
        return applied
    except (OSError, AttributeError, ctypes.ArgumentError):
        return False


def animations_enabled() -> bool:
    """Respect OS reduced-motion setting (SPI_GETCLIENTAREAANIMATION = 0x1042)."""
    if os.name != "nt":
        return True
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        spi = getattr(user32, "SystemParametersInfoW", None)
        if spi is None:
            return True
        spi.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
        spi.restype = wintypes.BOOL
        enabled = wintypes.BOOL(1)
        if spi(0x1042, 0, ctypes.byref(enabled), 0):
            return bool(enabled.value)
    except (OSError, AttributeError, ctypes.ArgumentError):
        pass
    return True


def details_required_for_card(card: dict | None) -> bool:
    """Return True when Gate 1 / Gate 4 / Rebind evidence must be expanded and scrolled to bottom."""
    if not isinstance(card, dict):
        return False
    if _is_local_policy_item(card) or _is_local_provider_switch_item(card):
        return False
    admin_req = card.get("adminRequest")
    return bool(
        card.get("branches")
        or card.get("draft")
        or card.get("rebind")
        or card.get("cliRepin")
        or card.get("tool") in ("accept_task", "rebind_session")
        or (isinstance(admin_req, dict) and admin_req.get("kind") == "rebind_session")
    )


def approval_details_viewed(card, visible_end: float, *, details_open: bool = True) -> bool:
    """Require full evidence details to be expanded AND scrolled to bottom for Gate 1/4/rebind."""
    if not details_required_for_card(card):
        return True
    return bool(details_open and visible_end == 1.0)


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


def _format_history_ts(ts_val: float | int | None) -> str:
    if ts_val is None:
        return "未知时间"
    try:
        return datetime.fromtimestamp(float(ts_val)).strftime("%m-%d %H:%M")
    except (OSError, OverflowError, ValueError, TypeError):
        return "未知时间"


def _filter_history_items(items: list[dict], outcome_filter: str) -> list[dict]:
    filt = str(outcome_filter or "all").strip().lower()
    if filt in ("", "all"):
        return list(items)
    if filt == "approved":
        return [it for it in items if it.get("outcome") in ("approved", "used")]
    return [it for it in items if it.get("outcome") == filt]


def _merge_local_provider_history(history_items: list[dict], provider_switch_store) -> list[dict]:
    merged = list(history_items)
    seen = {(str(it.get("kind") or ""), str(it.get("request_id") or it.get("id") or "")) for it in merged}
    if provider_switch_store is None:
        return merged
    for status_name, outcome_key, outcome_label in (
        ("applied", "used", "已批准 · 已使用 (High-only)"),
        ("rejected", "rejected", "已拒绝 (High-only)"),
    ):
        try:
            rows = provider_switch_store.list_items(status=status_name) or []
        except Exception:
            rows = []
        for req in rows[:20]:
            req_id = str(req.get("requestId") or "")
            if not req_id or ("provider_switch", req_id) in seen:
                continue
            seen.add(("provider_switch", req_id))
            prov = str(req.get("providerName") or req.get("providerId") or "")
            role = str(req.get("role") or "")
            ts = req.get("decidedAt") or req.get("createdAt")
            sort_v = float(ts) if isinstance(ts, (int, float)) else 0.0
            merged.append({
                "kind": "provider_switch",
                "kind_label": "配置切换",
                "id": req_id,
                "request_id": req_id,
                "title": f"切换 {role} 配置至「{prov}」",
                "summary": "本地配置文件切换记录（High-only，已备份原文件）",
                "outcome": outcome_key,
                "outcome_label": outcome_label,
                "decided_at": sort_v or None,
                "time_known": bool(sort_v),
                "sort_ts": sort_v,
                "roles": [{"name": role, "is_lead": False}] if role else [],
                "meta": {
                    "request_id": req_id,
                    "provider_id": str(req.get("providerId") or ""),
                    "sha256": str(req.get("settingsDigest") or "")[:24],
                },
            })
    merged.sort(key=lambda it: (-float(it.get("sort_ts") or 0.0), str(it.get("kind") or ""), str(it.get("id") or "")))
    return merged[:50]


def _should_show_footer(*, active_tab: str, pending_count: int, challenge_active: bool = False) -> bool:
    return active_tab == "pending" and pending_count > 0 and not challenge_active


_PROVIDER_SWITCH_ALLOWLIST = (
    "requestId",
    "role",
    "appType",
    "providerId",
    "providerName",
    "settingsDigest",
    "targetFiles",
    "requestedBy",
    "reason",
    "requestedAt",
    "status",
)


def _is_local_policy_item(item: dict) -> bool:
    src = str(item.get("_ui_source") or "")
    if src == "local_policy":
        return True
    if src in ("coordinator", "local_provider_switch") or isinstance(item.get("adminRequest"), dict):
        return False
    return str(item.get("_ui_kind") or "") in ("local_policy", "policy")


def _is_local_provider_switch_item(item: dict) -> bool:
    src = str(item.get("_ui_source") or "")
    if src == "local_provider_switch":
        return True
    if src in ("coordinator", "local_policy") or isinstance(item.get("adminRequest"), dict):
        return False
    return str(item.get("_ui_kind") or "") in (
        "local_provider_switch",
        "provider_switch",
    )


def _gesture_lock_token(item: dict | None, decision: str) -> tuple | None:
    if not isinstance(item, dict) or decision not in ("approve", "reject"):
        return None
    if _is_local_provider_switch_item(item):
        sw_key = _switch_gesture_key(item)
        if sw_key is None or not str(item.get("settingsDigest") or ""):
            return None
        return ("local_provider_switch", sw_key, decision)
    if _is_local_policy_item(item):
        req_id = str(item.get("requestId") or item.get("target_policy") or "")
        target_pol = str(item.get("target_policy") or "")
        if not req_id or not target_pol:
            return None
        return ("local_policy", req_id, target_pol, decision)
    kind = str(item.get("_ui_kind") or item.get("tool") or "card")
    req_id = str(item.get("requestId") or "")
    digest_val = str(item.get("displayedDigest") or "")
    if not req_id or not digest_val:
        return None
    return ("coordinator", kind, req_id, digest_val, decision)


def _batch_sort_priority(item: dict) -> int:
    """Dependency-safe order: policy -> rebind -> accept -> switch_lead -> cli_repin -> start -> local_provider_switch."""
    if _is_local_policy_item(item):
        return 0
    if _is_local_provider_switch_item(item):
        return 6
    adm = item.get("adminRequest") if isinstance(item.get("adminRequest"), dict) else {}
    akind = str(adm.get("kind") or item.get("tool") or "")
    if akind == "policy":
        return 0
    if akind == "rebind_session":
        return 1
    if akind == "accept_task":
        return 2
    if akind == "switch_lead":
        return 3
    if akind == "cli_repin":
        return 4
    if akind in ("propose_task", "start_task"):
        return 5
    return 7


def _batch_ordered_items(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda it: (_batch_sort_priority(it), str(it.get("requestId") or "")))


def _batch_gesture_lock_token(items: list[dict], decision: str) -> tuple | None:
    if not items or decision not in ("approve", "reject"):
        return None
    tokens = []
    for item in items:
        tok = _gesture_lock_token(item, decision)
        if tok is None:
            return None
        tokens.append(tok)
    return ("batch", decision, tuple(sorted(tokens, key=repr)))


def _batch_requires_details(items: list[dict]) -> bool:
    return any(details_required_for_card(it) for it in items)


def _batch_details_viewed(items: list[dict], visible_end: float, *, details_open: bool) -> bool:
    if not items:
        return False
    if not _batch_requires_details(items):
        return True
    return bool(details_open) and float(visible_end) >= 0.999


def _summarize_batch_outcomes(outcomes: list[tuple[str, str, str]], decision: str) -> str:
    total = len(outcomes)
    if total == 0:
        return ""
    ok_items = [o for o in outcomes if o[1] in ("approved", "rejected")]
    failed_items = [o for o in outcomes if o[1] not in ("approved", "rejected")]
    if not failed_items:
        verb = "批准" if decision == "approve" else "拒绝"
        if total == 1:
            detail = ok_items[0][2]
            return detail or f"已{verb}并记入历史"
        return f"已一次性{verb} {total} 项并记入历史"
    fail_desc = "；".join(f"{t}: {d or st}" for t, st, d in failed_items[:2])
    if len(failed_items) > 2:
        fail_desc += f" 等 {len(failed_items)} 项"
    return f"批量处理完成：成功 {len(ok_items)}/{total} 项（未生效：{fail_desc}）"


_SLEEP_FAILURE_COOLDOWN_SEC = 60.0
_SLEEP_MAX_FAILURES_PER_TOKEN = 3


class SleepModeController:
    """In-memory High-IL auto-approve controller for unattended overnight runs.

    Never persisted to disk and never enabled at startup; only toggled by a physical
    mouse gesture inside the High-IL approval console. Deduplicates and backs off
    repeatedly failing items so a broken/stale request cannot tight-loop the coordinator.
    """

    def __init__(
        self,
        *,
        failure_cooldown_sec: float = _SLEEP_FAILURE_COOLDOWN_SEC,
        max_failures_per_token: int = _SLEEP_MAX_FAILURES_PER_TOKEN,
    ) -> None:
        self.enabled: bool = False
        self.auto_approved_count: int = 0
        self.pause_on_partial_success = True
        self.epoch: int = 0
        self.cancel_event: threading.Event = threading.Event()
        self.cancel_event.set()
        self._failure_cooldown_sec = max(1.0, float(failure_cooldown_sec))
        self._max_failures = max(1, int(max_failures_per_token))
        # token -> (failure_count, next_retry_monotonic)
        self._failures: dict[tuple, tuple[int, float]] = {}

    def set_enabled(self, on: bool) -> bool:
        target = bool(on)
        if target and not self.enabled:
            self.enabled = True
            self.epoch += 1
            self.cancel_event = threading.Event()
            self.auto_approved_count = 0
            self._failures.clear()
        elif not target and self.enabled:
            self.enabled = False
            self.pause_on_partial_success = True
            self.epoch += 1
            self.cancel_event.set()
            self._failures.clear()
        return self.enabled

    def toggle(self) -> bool:
        return self.set_enabled(not self.enabled)

    def prune(self, live_tokens: set[tuple]) -> None:
        if self._failures:
            stale = [tok for tok in self._failures if tok not in live_tokens]
            for tok in stale:
                self._failures.pop(tok, None)

    def is_suppressed(self, item: dict, *, now: float | None = None) -> bool:
        tok = _gesture_lock_token(item, "approve")
        if tok is None:
            return True
        rec = self._failures.get(tok)
        if rec is None:
            return False
        ts = time.monotonic() if now is None else float(now)
        cnt, retry_at = rec
        return cnt >= self._max_failures or ts < retry_at

    def holds_partial_final(self, item: dict) -> bool:
        pool = item.get("poolFinal")
        return (self.enabled and self.pause_on_partial_success
                and str(item.get("requestId", "")).startswith("final-")
                and isinstance(pool, dict) and pool.get("partialSuccess") is True)

    def filter_actionable(self, items: list[dict], *, now: float | None = None) -> list[dict]:
        if not self.enabled:
            return []
        if not items:
            self.prune(set())
            return []
        ts = time.monotonic() if now is None else float(now)
        live_tokens: set[tuple] = set()
        actionable: list[dict] = []
        for it in items:
            tok = _gesture_lock_token(it, "approve")
            if tok is None:
                continue
            live_tokens.add(tok)
            if self.holds_partial_final(it):
                continue
            rec = self._failures.get(tok)
            if rec is not None:
                cnt, retry_at = rec
                if cnt >= self._max_failures or ts < retry_at:
                    continue
            actionable.append(it)
        self.prune(live_tokens)
        return actionable

    def record_outcomes(
        self,
        token_outcomes: list[tuple[tuple | None, str]],
        *,
        now: float | None = None,
    ) -> tuple[int, int]:
        ts = time.monotonic() if now is None else float(now)
        approved_now = 0
        failed_now = 0
        for tok, status in token_outcomes:
            if status == "approved":
                approved_now += 1
                self.auto_approved_count += 1
                if tok is not None:
                    self._failures.pop(tok, None)
            else:
                failed_now += 1
                if tok is not None:
                    prev_cnt = self._failures.get(tok, (0, 0.0))[0]
                    self._failures[tok] = (prev_cnt + 1, ts + self._failure_cooldown_sec)
        return approved_now, failed_now


def _approval_preview(value: str, limit: int) -> str:
    compact = " ".join(value.split())
    return compact if len(compact) <= limit else compact[:limit - 1] + "…"


def _card_kind_and_copy(card: dict, policies: dict[str, str]) -> dict:
    """Project raw card dicts into structured plain-Chinese view model plus technical details."""
    if _is_local_policy_item(card):
        norm = normalize_policy_request(card) or {}
        label = norm.get("target_label") or str(card.get("target_policy") or "")
        return {
            "kind": "policy",
            "badge": "审批策略",
            "title": f"调整默认审批方式为「{label}」",
            "summary": "确认后将影响后续新建任务的授权节奏，正在执行的任务保持不变。",
            "roles": [{"name": norm.get("requested_by") or "工作台", "is_lead": True}],
            "details": [
                ("目标策略", f"{label} ({norm.get('target_policy', '')})"),
                ("发起说明", norm.get("reason") or "未填写说明"),
            ],
            "requires_details": False,
        }
    if _is_local_provider_switch_item(card):
        prov = str(card.get("providerName") or card.get("providerId") or "")
        role = str(card.get("role") or "")
        return {
            "kind": "provider_switch",
            "badge": "配置切换",
            "title": f"将 {role} 配置切换为「{prov}」",
            "summary": "系统已核对配置文件完整性，批准前会自动备份原有配置。",
            "roles": [{"name": role, "is_lead": False}] if role else [],
            "details": [
                ("请求编号", str(card.get("requestId") or "")),
                ("目标配置", f"{prov} ({card.get('providerId', '')})"),
                ("文件摘要", str(card.get("settingsDigest") or "")),
            ],
            "requires_details": False,
        }
    if isinstance(card.get("adminRequest"), dict):
        adm = card["adminRequest"]
        akind = str(adm.get("kind") or "")
        target = adm.get("target") or {}
        admin_details = [
            ("请求编号", str(card.get("requestId") or "")),
            ("当前代次", str(card.get("controlGeneration") or "")),
            ("绑定摘要", str(adm.get("digest") or "")[:32]),
            ("到期时间", datetime.fromtimestamp(card["expiresAt"]).strftime("%H:%M:%S")),
        ]
        if akind == "switch_lead":
            title = f"把当前主控切换为 {target.get('target_role', '')}"
            summary = "确认后后续任务拆解与验收调度由新主控接管，旧代次待起跑授权将失效。"
            roles = [
                {"name": f"原主控: {target.get('expected_role', '')}", "is_lead": False},
                {"name": f"新主控: {target.get('target_role', '')}", "is_lead": True},
            ]
        elif akind == "policy":
            pol = str(target.get("policy") or "")
            pol_label = policies.get(pol, pol)
            title = f"调整审批策略为「{pol_label}」"
            summary = str(target.get("reason") or "工作台发起的审批档位切换请求，物理点击后即时生效。")
            roles = [{"name": str(target.get("requested_by") or "工作台"), "is_lead": True}]
            admin_details.insert(0, ("目标策略", f"{pol_label} ({pol})" if pol_label != pol else pol))
        else:
            title = f"授权发起 {target.get('role', '')} 会话换绑"
            summary = "批准后将生成安全换绑引导并核验目标会话空闲状态。"
            roles = [{"name": str(target.get("role") or ""), "is_lead": False}]
        return {
            "kind": akind or "admin",
            "badge": str(adm.get("kindLabel") or "管理确认"),
            "title": title,
            "summary": summary,
            "roles": roles,
            "details": admin_details,
            "requires_details": akind == "rebind_session",
        }

    details: list[tuple[str, str]] = [
        ("请求编号", str(card["requestId"])),
        ("宿主", str(card["host"])),
        ("操作", str(card["tool"])),
        ("任务标识", str(card["taskId"])),
        ("尝试轮次", f"a{card['attempt']}"),
        ("到期时间", datetime.fromtimestamp(card["expiresAt"]).strftime("%H:%M:%S")),
    ]
    if card.get("deploymentId") and card.get("ledgerId"):
        details.extend([("部署标识", str(card["deploymentId"])), ("账本标识", str(card["ledgerId"]))])
    if card.get("cliRepin"):
        repin = card["cliRepin"]
        candidate = repin["candidate"]
        details.extend([
            ("签名发布者", candidate["publisher"]),
            ("登记代次", str(repin["generation"])),
            ("旧主程序摘要", repin["oldPin"]["sha256"]),
        ])
        for label, item in candidate["files"].items():
            details.extend([("待确认文件", item["path"]), ("旧 SHA-256", repin["oldPin"][label]),
                            ("新 SHA-256", item["sha256"])])
        return {
            "kind": "cli_repin", "badge": "CLI 重新固定", "title": f"确认 {repin['role']} 的新版 CLI 文件",
            "summary": "批准后将核对文件摘要和执行参数，再供后续任务使用。",
            "roles": [{"name": repin["role"], "is_lead": False}], "details": details, "requires_details": True,
        }
    if card.get("rebind"):
        ch = card["rebind"]
        details.extend([
            ("目标端", str(ch["role"])),
            ("旧会话", str(ch["oldSession"])),
            ("新会话", str(ch["newSession"])),
            ("新代次", str(ch["newGeneration"])),
        ])
        return {
            "kind": "rebind_session",
            "badge": "会话换绑",
            "title": f"更换 {ch['role']} 执行会话绑定",
            "summary": "确认后将把后续任务派发切换至新核验会话，旧会话绑定将自动作废。",
            "roles": [{"name": str(ch["role"]), "is_lead": False}],
            "details": details,
            "requires_details": True,
        }
    if card.get("draft"):
        draft = card["draft"]
        lead = str(draft.get("leadRole") or "codex")
        policy = card.get("approvalPolicy", "default")
        roles = [{"name": f"{lead} 主控", "is_lead": True}]
        details.extend([
            ("完整任务标题", str(draft.get("title") or "")),
            ("完整任务范围", str(draft.get("scope") or "")),
        ])
        for step in draft.get("plan", []):
            p = str(step.get("participant") or "")
            if p and p != lead:
                roles.append({"name": p, "is_lead": False})
            ep = step.get("exclusive_paths") or []
            desc = f"{step['task_role']} [白名单: {', '.join(ep)}]" if ep else str(step["task_role"])
            details.append((f"分工 · {p}", desc))
            model = draft.get("modelOverrides", {}).get(p)
            effort = draft.get("effortOverrides", {}).get(p)
            if model:
                details.append((f"模型 · {p}", f"{model} / {effort}" if effort else str(model)))
            selection_digest = card.get("zcodeSelectionDigest")
            if p == "zcode" and isinstance(selection_digest, str) and re.fullmatch(r"[a-f0-9]{64}", selection_digest):
                details.append(("供应商配置摘要 · zcode", selection_digest))
            mode = frozen_execution_modes(card).get(p)
            if mode in ("cli", "desktop"):
                details.append((f"方式 · {p}", "CLI" if mode == "cli" else "桌面端原会话"))
            cli_identity = card.get("cliExecutionIdentities", {}).get(p)
            if mode == "cli" and cli_identity:
                details.append((f"CLI 执行版本 · {p}", str(cli_identity["cliVersion"])))
                details.append((f"CLI 二进制摘要 · {p}", str(cli_identity["cliSha256"])))
        details.extend([
            ("审批策略", policies.get(policy, str(policy))),
            ("参数摘要", str(card["argsSha"])[:32]),
        ])
        if draft.get("projectWorkspace"):
            details.append(("目标仓库", str(draft["projectWorkspace"])))
        for mount in draft.get("readonlyMounts", ()):
            details.append(("只读挂载", f"{mount['target']} ← {mount['source']} · {mount['fingerprint']}"))
        if draft.get("goal"):
            details.append(("任务目标", str(draft["goal"])))
        if card.get("baseCommit"):
            details.append(("代码基线", str(card["baseCommit"])))
        if draft.get("blueprintDigest"):
            details.append(("蓝图摘要", str(draft["blueprintDigest"])))
        if draft.get("cards"):
            details.extend([
                ("允许通过部分工单", "是" if draft["allowPartialAcceptance"] else "否"),
                ("允许主控兜底", "是" if draft["rescueByLead"] else "否"),
            ])
            for item in draft["cards"]:
                details.extend([
                    (item["cardId"], item["title"]),
                    ("候选执行端", " → ".join(item["eligibleRoles"])),
                    ("最多执行轮次", str(item["maxAttempts"])),
                    ("独占写域", "\n".join(item["paths"])),
                    ("交付要求", item["summary"]),
                ])
                vcmds = item.get("verifyCommands")
                if isinstance(vcmds, list) and vcmds:
                    import shlex
                    details.append((
                        "强验证命令",
                        "\n".join(shlex.join(str(part) for part in cmd) if isinstance(cmd, list) else str(cmd) for cmd in vcmds),
                    ))
        return {
            "kind": "task",
            "badge": "开启任务",
            "title": f"开启任务「{draft.get('title', '')}」",
            "summary": str(draft.get("scope") or "按已确认方案分配任务并受独立写锁保护。"),
            "roles": roles,
            "details": details,
            "requires_details": True,
        }
    if card.get("tool") == "accept_task":
        from trisession.snapshot import _public_ref

        pub_ref = _public_ref("TASK", card["taskId"]) if card.get("deploymentId") else card["taskId"]
        details.insert(3, ("看板单号", str(pub_ref)))
        if card.get("blueprintDigest"):
            details.append(("蓝图摘要", str(card["blueprintDigest"])))
        for art in card.get("artifacts", []):
            details.append((f"工件 · {art.get('name', '')}", str(art.get("sha256") or "")[:32]))
            if art.get("commit"):
                details.append(("固定提交", str(art["commit"])))
        pool = card.get("poolFinal")
        if pool:
            labels = {"passed": "通过", "rescued_passed": "兜底通过", "failed_exhausted": "执行失败",
                      "rescue_failed": "兜底失败", "blocked_non_retryable": "受阻"}
            details.append(("批次验收", "仅签发通过工单" if pool["partialSuccess"] else "全部工单通过"))
            for item in pool["cards"]:
                details.append((item["cardId"], f"{labels[item['state']]} · {item['role']}"))
        return {
            "kind": "accept",
            "badge": "交付终验",
            "title": f"终验并放行任务 {pub_ref}",
            "summary": "所有分支核验与签名凭证检查已备齐，批准后正式写入完成记录。",
            "roles": [{"name": str(card.get("leadRole") or "codex"), "is_lead": True}],
            "details": details,
            "requires_details": True,
        }
    return {
        "kind": "tool",
        "badge": "操作确认",
        "title": f"{card['host']} 请求执行 {card['tool']}",
        "summary": "请确认该受控工具调用属于当前正在协作的任务步骤。",
        "roles": [{"name": str(card["host"]), "is_lead": False}],
        "details": details,
        "requires_details": bool(card.get("branches")),
    }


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
    from tkinter import font, ttk

    enable_win32_dpi_v2()

    bg_page = "#F7F8FA"
    bg_card = "#FFFFFF"
    bg_soft = "#F1F4F9"
    bg_seg = "#E8ECF2"
    border_subtle = "#E2E8F0"
    fg_primary = "#0F172A"
    fg_secondary = "#475569"
    fg_muted = "#64748B"
    fg_accent = "#2563EB"
    fg_success = "#15803D"
    fg_danger = "#B91C1C"

    font_title = ("Microsoft YaHei UI", 10, "bold")
    font_h1 = ("Microsoft YaHei UI", 10, "bold")
    font_body = ("Microsoft YaHei UI", 9)
    font_small = ("Microsoft YaHei UI", 8)
    font_mono = ("Consolas", 8)

    app = tk.Tk()
    app.title(policy_bridge.WINDOW_TITLE)
    app.configure(bg=bg_page)
    try:
        dpi_scale = max(1.0, float(app.winfo_fpixels("1i")) / 96.0)
    except Exception:
        dpi_scale = 1.0

    def _px(v: int) -> int:
        return max(1, int(round(v * dpi_scale)))

    compact_w, compact_h = _px(460), _px(600)

    def _place_window() -> None:
        left, top, width, height = _primary_work_area(app.winfo_screenwidth(), app.winfo_screenheight())
        margin_x, margin_y = min(_px(28), width // 16), min(_px(36), height // 12)
        client_w = min(compact_w, max(1, width - 2 * margin_x))
        client_h = min(compact_h, max(1, height - 2 * margin_y))
        app.minsize(min(_px(380), client_w), min(_px(460), client_h))
        app.geometry(right_middle_geometry(
            width, height, client_w, client_h,
            margin_x=margin_x, margin_y=margin_y, origin_x=left, origin_y=top,
        ))

    app.resizable(True, True)
    _place_window()

    style = ttk.Style()
    if "clam" in style.theme_names():
        style.theme_use("clam")
    style.configure("Surface.TFrame", background=bg_page)
    style.configure("Card.TFrame", background=bg_card)
    style.configure("Soft.TFrame", background=bg_soft)

    policies = {**policy_bridge.POLICY_LABELS, "default": policy_bridge.POLICY_LABELS["auto"]}

    # Runtime state
    active_tab = "pending"
    cards: list[dict] = []
    pending_index = 0
    details_open = False
    active_policy_request = normalize_policy_request(pending_policy_request)
    active_switch_request: dict | None = None
    challenge_text = ""
    challenge_expires = 0.0
    active_challenges: list[dict] = []
    rendered_challenges = ()
    history_items: list[dict] = []
    history_filter = "all"
    selected_history: dict | None = None
    displayed_key: tuple | None = None
    last_rendered_key: tuple | None = None
    last_rendered_details: list[tuple[str, str]] | None = None
    unselected_keys: set[tuple] = set()
    last_batch_list_sig: tuple | None = None
    poll_error_active = False
    render_error_active = False
    history_error_active = False
    decision_in_flight = False
    decision_queue: queue.SimpleQueue = queue.SimpleQueue()
    mouse = MouseApproval()
    reject_mouse = MouseApproval()
    sleep_mouse = MouseApproval()
    sleep_ctrl = SleepModeController()
    presenter = IdlePresentationController(auto_hide_when_idle=auto_hide_when_idle)
    hide_timer = None
    clear_prog_timer = None
    expecting_programmatic_show = False

    shell = tk.Frame(app, bg=bg_page)
    shell.pack(expand=True, fill=tk.BOTH)

    # Top minimalist header: Brand + [待确认 | 历史] segmented pill + 收起
    header = tk.Frame(shell, bg=bg_page, padx=_px(16), pady=_px(6))
    header.pack(fill=tk.X)
    tk.Frame(shell, bg=border_subtle, height=1).pack(fill=tk.X)

    tk.Label(header, text="Team up", bg=bg_page, fg=fg_primary, font=font_title).pack(side=tk.LEFT)

    seg_wrap = tk.Frame(header, bg=bg_seg, padx=_px(3), pady=_px(3))
    seg_wrap.pack(side=tk.LEFT, padx=(_px(10), 0))
    pending_tab_btn = tk.Label(
        seg_wrap, text="待确认", bg=bg_card, fg=fg_primary, font=font_body, padx=_px(10), pady=_px(4), cursor="hand2"
    )
    pending_tab_btn.pack(side=tk.LEFT)
    history_tab_btn = tk.Label(
        seg_wrap, text="历史", bg=bg_seg, fg=fg_muted, font=font_body, padx=_px(10), pady=_px(4), cursor="hand2"
    )
    history_tab_btn.pack(side=tk.LEFT)

    if auto_hide_when_idle:
        collapse_btn = tk.Label(
            header, text="收起", bg=bg_page, fg=fg_muted, font=font_small, padx=_px(6), pady=_px(4), cursor="hand2"
        )
        collapse_btn.pack(side=tk.RIGHT)

    sleep_btn = tk.Label(
        header,
        text="睡觉模式",
        bg=bg_soft,
        fg=fg_secondary,
        font=font_small,
        padx=_px(8),
        pady=_px(4),
        cursor="hand2",
        takefocus=False,
    )
    sleep_btn.pack(side=tk.RIGHT, padx=(0, _px(4)))

    sleep_banner = tk.Frame(shell, bg="#EEF2FF", padx=_px(16), pady=_px(5))
    sleep_off_btn = tk.Label(
        sleep_banner,
        text="关闭",
        bg="#E0E7FF",
        fg="#3730A3",
        font=font_small,
        padx=_px(8),
        pady=_px(2),
        cursor="hand2",
        takefocus=False,
    )
    sleep_off_btn.pack(side=tk.RIGHT, padx=(_px(8), 0))
    sleep_banner_lbl = tk.Label(
        sleep_banner,
        text="🌙 睡觉模式已开启 · 自动批复全部审核单 · 已批复 0 单",
        bg="#EEF2FF",
        fg="#3730A3",
        font=font_small,
        anchor="w",
    )
    sleep_banner_lbl.pack(fill=tk.X, anchor="w")
    sleep_partial_value = tk.BooleanVar(value=True)
    sleep_partial = tk.Checkbutton(
        sleep_banner,
        variable=sleep_partial_value,
        text="仅全绿自动终验（存在失败卡暂停待审）",
        bg="#EEF2FF",
        fg="#3730A3",
        font=font_small,
        takefocus=False,
    )
    sleep_partial.pack(anchor="w")

    feedback_var = tk.StringVar(value="")
    feedback_lbl = tk.Label(
        shell, textvariable=feedback_var, bg=bg_page, fg=fg_accent, font=font_small, anchor="w", padx=_px(16)
    )

    content_area = tk.Frame(shell, bg=bg_page, padx=_px(16), pady=_px(7))
    content_area.pack(expand=True, fill=tk.BOTH)

    # Bottom sticky action bar (always packed with side=BOTTOM before content_area so it stays visible)
    footer_sep = tk.Frame(shell, bg=border_subtle, height=1)
    footer = tk.Frame(shell, bg=bg_card, padx=_px(16), pady=_px(6))
    reject_btn = tk.Label(
        footer,
        text="拒绝",
        bg=bg_soft,
        fg=fg_secondary,
        font=font_title,
        padx=_px(18),
        pady=_px(6),
        cursor="hand2",
        takefocus=False,
    )
    approve_btn = tk.Label(
        footer,
        text="批准",
        bg=fg_accent,
        fg="#FFFFFF",
        font=font_title,
        padx=_px(24),
        pady=_px(6),
        cursor="hand2",
        takefocus=False,
    )
    reject_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, _px(8)))
    approve_btn.pack(side=tk.RIGHT, fill=tk.X, expand=True)

    # Pending view widgets
    pending_frame = tk.Frame(content_area, bg=bg_page)
    challenge_row = tk.Frame(pending_frame, bg=bg_page)
    challenge_row.pack(fill=tk.X)
    pager_row = tk.Frame(pending_frame, bg=bg_page)
    pager_lbl = tk.Label(pager_row, text="", bg=bg_page, fg=fg_muted, font=font_small)
    pager_lbl.pack(side=tk.LEFT)
    next_card_btn = tk.Label(pager_row, text="下一条", bg=bg_card, fg=fg_secondary, font=font_small, padx=8, pady=2, cursor="hand2")
    prev_card_btn = tk.Label(pager_row, text="上一条", bg=bg_card, fg=fg_secondary, font=font_small, padx=8, pady=2, cursor="hand2")
    next_card_btn.pack(side=tk.RIGHT, padx=(4, 0))
    prev_card_btn.pack(side=tk.RIGHT)

    card_box = tk.Frame(
        pending_frame, bg=bg_card, highlightthickness=1, highlightbackground=border_subtle, padx=_px(16), pady=_px(7)
    )
    card_top = tk.Frame(card_box, bg=bg_card)
    card_top.pack(fill=tk.X)
    card_badge = tk.Label(card_top, text="", bg="#DBEAFE", fg=fg_accent, font=font_small, padx=_px(8), pady=_px(2))
    card_badge.pack(side=tk.LEFT)
    card_time = tk.Label(card_top, text="", bg=bg_card, fg=fg_muted, font=font_small)
    card_time.pack(side=tk.RIGHT)

    card_title = tk.Label(card_box, text="", bg=bg_card, fg=fg_primary, font=font_h1, justify=tk.LEFT, anchor="w", wraplength=_px(396))
    card_title.pack(fill=tk.X, pady=(_px(6), _px(2)))
    card_summary = tk.Label(card_box, text="", bg=bg_card, fg=fg_secondary, font=font_body, justify=tk.LEFT, anchor="w", wraplength=_px(396))
    card_summary.pack(fill=tk.X, pady=(0, _px(6)))

    def _on_card_configure(event):
        wrap = max(_px(220), int(event.width) - _px(32))
        card_title.configure(wraplength=wrap)
        card_summary.configure(wraplength=wrap)

    card_box.bind("<Configure>", _on_card_configure)

    roles_row = tk.Frame(card_box, bg=bg_card)
    roles_row.pack(fill=tk.X, pady=(0, _px(6)))

    # Height-capped scrollable container for batch checklist so 10+ pending items never squish the details body to 0px.
    batch_list_wrap = tk.Frame(card_box, bg=bg_card)
    batch_list_canvas = tk.Canvas(
        batch_list_wrap, bg=bg_card, highlightthickness=0, borderwidth=0, height=_px(136)
    )
    batch_list_scroll = ttk.Scrollbar(batch_list_wrap, orient=tk.VERTICAL, command=batch_list_canvas.yview)
    batch_list_box = tk.Frame(batch_list_canvas, bg=bg_card)
    batch_list_win = batch_list_canvas.create_window((0, 0), window=batch_list_box, anchor="nw")

    def _on_batch_box_configure(_e=None):
        batch_list_canvas.configure(scrollregion=batch_list_canvas.bbox("all"))
        req_h = max(_px(44), min(_px(160), batch_list_box.winfo_reqheight()))
        batch_list_canvas.configure(height=req_h)
        if batch_list_box.winfo_reqheight() > _px(160):
            if not batch_list_scroll.winfo_manager():
                batch_list_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        elif batch_list_scroll.winfo_manager():
            batch_list_scroll.pack_forget()

    batch_list_box.bind("<Configure>", _on_batch_box_configure)
    batch_list_canvas.bind(
        "<Configure>", lambda e: batch_list_canvas.itemconfigure(batch_list_win, width=max(1, e.width))
    )
    batch_list_canvas.configure(yscrollcommand=batch_list_scroll.set)
    batch_list_canvas.pack(side=tk.LEFT, fill=tk.X, expand=True)

    challenge_copy_btn = tk.Label(
        card_box, text="复制挑战码", bg=bg_soft, fg=fg_accent, font=font_small, padx=_px(10), pady=_px(4), cursor="hand2"
    )

    details_toggle_row = tk.Frame(card_box, bg=bg_card)
    details_toggle_row.pack(fill=tk.X)
    details_toggle_btn = tk.Label(
        details_toggle_row, text="查看核对细节 ▾", bg=bg_card, fg=fg_accent, font=font_small, cursor="hand2"
    )
    details_toggle_btn.pack(side=tk.LEFT)
    details_hint_lbl = tk.Label(details_toggle_row, text="", bg=bg_card, fg="#B45309", font=font_small)
    details_hint_lbl.pack(side=tk.RIGHT)

    details_wrap = tk.Frame(card_box, bg=bg_soft, highlightthickness=1, highlightbackground=border_subtle, padx=_px(8), pady=_px(3))
    body = tk.Text(
        details_wrap,
        height=10,
        wrap=tk.WORD,
        state=tk.DISABLED,
        bg=bg_soft,
        fg=fg_primary,
        relief="flat",
        borderwidth=0,
        highlightthickness=0,
        font=font_mono,
    )
    body.tag_configure("key", foreground=fg_muted, font=font_small)
    line_height = max(font.Font(root=app, font=f).metrics("linespace") for f in (font_mono, font_small))
    scroll = ttk.Scrollbar(details_wrap, orient=tk.VERTICAL)
    body.pack(side=tk.LEFT, expand=True, fill=tk.BOTH)

    def _on_body_scroll(*args):
        scroll.set(*args)
        try:
            lo, hi = float(args[0]), float(args[1])
            if lo == 0.0 and hi == 1.0:
                if scroll.winfo_manager():
                    scroll.pack_forget()
            elif not scroll.winfo_manager():
                scroll.pack(side=tk.RIGHT, fill=tk.Y, before=body)
            _sync_approve_visual()
        except (ValueError, TypeError, IndexError):
            pass

    def _sync_visible_scroll(_e=None):
        if details_open and body.winfo_ismapped():
            lo, hi = body.yview()
            _on_body_scroll(lo, hi)

    scroll.configure(command=body.yview)
    body.configure(yscrollcommand=_on_body_scroll)
    body.bind("<Configure>", _sync_visible_scroll)

    empty_box = tk.Frame(pending_frame, bg=bg_page)
    tk.Label(empty_box, text="当前没有需要确认的操作", bg=bg_page, fg=fg_primary, font=font_h1).pack(pady=(56, 6))
    tk.Label(
        empty_box,
        text="有新任务启动、终验或关键变更时，窗口会自动浮起提示。",
        bg=bg_page,
        fg=fg_muted,
        font=font_body,
        wraplength=360,
        justify=tk.CENTER,
    ).pack()

    # History view widgets
    history_frame = tk.Frame(content_area, bg=bg_page)
    filter_row = tk.Frame(history_frame, bg=bg_page)
    filter_row.pack(fill=tk.X, pady=(0, 10))
    filter_buttons: dict[str, tk.Label] = {}
    for key_f, label_f in (("all", "全部"), ("approved", "已批准"), ("rejected", "已拒绝"), ("expired", "已过期")):
        btn_f = tk.Label(filter_row, text=label_f, bg=bg_card, fg=fg_muted, font=font_small, padx=10, pady=3, cursor="hand2")
        btn_f.pack(side=tk.LEFT, padx=(0, 6))
        filter_buttons[key_f] = btn_f

    hist_list_row = tk.Frame(history_frame, bg=bg_page)
    hist_list_row.pack(expand=True, fill=tk.BOTH)
    hist_list_canvas = tk.Canvas(hist_list_row, bg=bg_page, highlightthickness=0, borderwidth=0)
    hist_list_inner = tk.Frame(hist_list_canvas, bg=bg_page)
    hist_list_window = hist_list_canvas.create_window((0, 0), window=hist_list_inner, anchor="nw")
    hist_list_inner.bind("<Configure>", lambda _e: hist_list_canvas.configure(scrollregion=hist_list_canvas.bbox("all")))
    hist_list_canvas.bind("<Configure>", lambda e: hist_list_canvas.itemconfigure(hist_list_window, width=e.width))
    hist_list_scroll = ttk.Scrollbar(hist_list_row, orient=tk.VERTICAL, command=hist_list_canvas.yview, style="Thin.Vertical.TScrollbar")
    hist_list_canvas.configure(yscrollcommand=hist_list_scroll.set)
    hist_list_canvas.pack(side=tk.LEFT, expand=True, fill=tk.BOTH)
    hist_list_scroll.pack(side=tk.RIGHT, fill=tk.Y)
    hist_list_canvas.bind("<MouseWheel>", lambda e: hist_list_canvas.yview_scroll(int(-1 * (e.delta / 120)), "units"))

    hist_detail_frame = tk.Frame(history_frame, bg=bg_page)
    hist_back_btn = tk.Label(hist_detail_frame, text="← 返回历史列表", bg=bg_page, fg=fg_accent, font=font_small, cursor="hand2")
    hist_back_btn.pack(anchor="w", pady=(0, 8))
    hist_detail_text = tk.Text(
        hist_detail_frame,
        height=14,
        wrap=tk.WORD,
        state=tk.DISABLED,
        bg=bg_card,
        fg=fg_primary,
        relief="flat",
        highlightthickness=1,
        highlightbackground=border_subtle,
        padx=12,
        pady=10,
        font=font_body,
    )
    hist_detail_text.tag_configure("title", font=font_h1, foreground=fg_primary)
    hist_detail_text.tag_configure("key", foreground=fg_muted, font=font_small)
    hist_detail_text.pack(expand=True, fill=tk.BOTH)

    def _unified_pending_items() -> list[dict]:
        items: list[dict] = [dict(c, _ui_kind=c.get("tool") or "card", _ui_source="coordinator") for c in cards]
        if active_policy_request is not None:
            norm = normalize_policy_request(active_policy_request)
            if norm:
                norm["_ui_kind"] = "local_policy"
                norm["_ui_source"] = "local_policy"
                norm["requestId"] = f"policy-{norm.get('target_policy', 'auto')}"
                items.append(norm)
        if active_switch_request is not None:
            sw = {k: active_switch_request[k] for k in _PROVIDER_SWITCH_ALLOWLIST if k in active_switch_request}
            sw["_ui_kind"] = "local_provider_switch"
            sw["_ui_source"] = "local_provider_switch"
            items.append(sw)
        return items

    def _active_item() -> dict | None:
        items = _unified_pending_items()
        if not items:
            return None
        idx = min(max(0, pending_index), len(items) - 1)
        return items[idx]

    def _cancel_gestures():
        mouse.cancel()
        reject_mouse.cancel()
        sleep_mouse.cancel()

    def _sync_sleep_ui() -> None:
        # Never mutate app.title(): policy_bridge verifies exact HWND title == WINDOW_TITLE.
        if sleep_ctrl.enabled:
            cnt = sleep_ctrl.auto_approved_count
            sleep_btn.configure(text="🌙 睡觉中", bg="#EEF2FF", fg="#3730A3")
            held = any(sleep_ctrl.holds_partial_final(card) for card in cards)
            status = " · 部分成功 · 等待人工审 Diff" if held else ""
            sleep_partial_value.set(sleep_ctrl.pause_on_partial_success)
            sleep_banner_lbl.configure(text=f"🌙 睡觉模式已开启 · 已批复 {cnt} 单{status}")
            if not sleep_banner.winfo_manager():
                anchor = feedback_lbl if feedback_lbl.winfo_manager() else content_area
                sleep_banner.pack(fill=tk.X, before=anchor)
        else:
            sleep_btn.configure(text="睡觉模式", bg=bg_soft, fg=fg_secondary)
            if sleep_banner.winfo_manager():
                sleep_banner.pack_forget()

    def _set_feedback(msg: str, *, fg: str | None = None) -> None:
        feedback_var.set(msg)
        feedback_lbl.configure(fg=fg or fg_accent)
        if msg:
            if not feedback_lbl.winfo_manager():
                feedback_lbl.pack(fill=tk.X, before=content_area)
        else:
            if feedback_lbl.winfo_manager():
                feedback_lbl.pack_forget()

    def _cancel_hide_timer() -> None:
        nonlocal hide_timer
        if hide_timer is not None:
            try:
                app.after_cancel(hide_timer)
            except Exception:
                pass
            hide_timer = None

    def _clear_programmatic_flag() -> None:
        nonlocal expecting_programmatic_show, clear_prog_timer
        clear_prog_timer = None
        expecting_programmatic_show = False

    def _show_window_now() -> None:
        nonlocal expecting_programmatic_show, clear_prog_timer
        _cancel_hide_timer()
        if clear_prog_timer is not None:
            try:
                app.after_cancel(clear_prog_timer)
            except Exception:
                pass
            clear_prog_timer = None
        expecting_programmatic_show = True
        if auto_hide_when_idle:
            _place_window()
        bring_window_to_front(app)
        clear_prog_timer = app.after(200, _clear_programmatic_flag)

    def dismiss_to_taskbar() -> None:
        _cancel_hide_timer()
        _cancel_gestures()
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
            and active_tab == "pending"
            and not presenter._manual_pinned
            and not sleep_ctrl.enabled
        ):
            try:
                app.iconify()
            except Exception:
                pass

    def _apply_presentation(*, delay_ms: int = 400) -> None:
        challenge_active = bool(challenge_text and challenge_expires > time.time())
        policy_target = active_policy_request.get("target_policy") if active_policy_request else None
        switch_req_id = active_switch_request.get("requestId") if active_switch_request else None
        card_keys = {(c["requestId"], c["displayedDigest"]) for c in cards}
        action = presenter.evaluate(
            card_keys=card_keys,
            policy_target=policy_target,
            challenge_active=challenge_active,
            drawer_open=False,
            switch_request_id=switch_req_id,
        )
        if sleep_ctrl.enabled and not any(sleep_ctrl.holds_partial_final(card) for card in cards):
            # Silent unattended mode: never pop window to front, steal focus, or play chime.
            _cancel_hide_timer()
            return
        if action == "show":
            _show_window_now()
            play_arrival_chime()
        elif action == "hide":
            _cancel_hide_timer()
            if not any((card_keys, policy_target, switch_req_id, challenge_active)):
                nonlocal hide_timer
                hide_timer = app.after(max(1, int(delay_ms)), _perform_idle_hide)

    def _details_visible_end() -> float:
        if (not details_open or not body.winfo_viewable()
                or body.winfo_height() < line_height + 2 * body.winfo_pixels(body.cget("pady"))
                or body.winfo_width() <= 2 * body.winfo_pixels(body.cget("padx"))):
            return 0.0
        return body.yview()[1]

    def _selected_pending_items() -> list[dict]:
        items = _unified_pending_items()
        if len(items) <= 1:
            return items
        selected = []
        for it in items:
            tok = _gesture_lock_token(it, "approve")
            if tok is not None and tok not in unselected_keys:
                selected.append(it)
        return selected

    def _sync_approve_visual() -> None:
        items = _unified_pending_items()
        if not items:
            return
        if decision_in_flight:
            approve_btn.configure(bg="#93C5FD", cursor="arrow")
            reject_btn.configure(cursor="arrow")
            return
        if len(items) > 1:
            selected = _selected_pending_items()
            sel_cnt = len(selected)
            approve_btn.configure(text=f"批准已选 ({sel_cnt})" if sel_cnt else "请先勾选审批项")
            reject_btn.configure(text=f"拒绝已选 ({sel_cnt})" if sel_cnt else "拒绝")
            if sel_cnt == 0:
                approve_btn.configure(bg="#93C5FD", cursor="arrow")
                reject_btn.configure(cursor="arrow")
                details_hint_lbl.configure(text="请至少勾选 1 项待确认单", fg=fg_muted)
                return
            reject_btn.configure(cursor="hand2")
            req_details = _batch_requires_details(selected)
            viewed = _batch_details_viewed(selected, _details_visible_end(), details_open=details_open)
            if req_details and not viewed:
                approve_btn.configure(bg="#93C5FD", cursor="arrow")
                details_hint_lbl.configure(text="滑到底部核对完所有勾选单后可一次批准", fg="#B45309")
            else:
                approve_btn.configure(bg=fg_accent, cursor="hand2")
                details_hint_lbl.configure(
                    text=f"已选 {sel_cnt} 项核对明细已完整展示" if (req_details and details_open) else f"已选 {sel_cnt} 项，点击一次即可合并提交",
                    fg=fg_muted,
                )
            return
        approve_btn.configure(text="批准")
        reject_btn.configure(text="拒绝")
        item = _active_item()
        if item is None:
            return
        reject_btn.configure(cursor="hand2")
        req_details = details_required_for_card(item)
        viewed = approval_details_viewed(
            item,
            _details_visible_end(),
            details_open=details_open,
        )
        if req_details and not viewed:
            approve_btn.configure(bg="#93C5FD", cursor="arrow")
            details_hint_lbl.configure(text="滑到底部核对后可批准", fg="#B45309")
        else:
            approve_btn.configure(bg=fg_accent, cursor="hand2")
            details_hint_lbl.configure(
                text="明细已完整展示" if (req_details and details_open) else "",
                fg=fg_muted,
            )

    def _render_chrome() -> None:
        items = _unified_pending_items()
        cnt = len(items)
        pending_tab_btn.configure(
            text=f"待确认 ({cnt})" if cnt > 0 else "待确认",
            bg=bg_card if active_tab == "pending" else bg_seg,
            fg=fg_primary if active_tab == "pending" else fg_muted,
        )
        history_tab_btn.configure(
            bg=bg_card if active_tab == "history" else bg_seg,
            fg=fg_primary if active_tab == "history" else fg_muted,
        )
        if active_tab == "pending":
            history_frame.pack_forget()
            pending_frame.pack(expand=True, fill=tk.BOTH)
        else:
            pending_frame.pack_forget()
            history_frame.pack(expand=True, fill=tk.BOTH)

        challenge_active = cnt == 0 and bool(challenge_text and challenge_expires > time.time())
        show_footer = _should_show_footer(
            active_tab=active_tab, pending_count=cnt, challenge_active=challenge_active
        )
        if show_footer:
            if not footer.winfo_manager():
                footer.pack(side=tk.BOTTOM, fill=tk.X, before=content_area)
                footer_sep.pack(side=tk.BOTTOM, fill=tk.X, before=content_area)
        else:
            if footer.winfo_manager():
                footer.pack_forget()
                footer_sep.pack_forget()

    def _copy_challenge(token: str, expires: float) -> None:
        if expires <= time.time():
            _set_feedback("挑战码已过期")
            return
        app.clipboard_clear()
        app.clipboard_append(token)
        _set_feedback("已复制挑战码")

    def _render_challenges() -> None:
        nonlocal rendered_challenges
        keys = tuple((item["role"], item["challenge"], item["expiresAt"]) for item in active_challenges)
        if keys == rendered_challenges:
            return
        rendered_challenges = keys
        for child in challenge_row.winfo_children():
            child.destroy()
        for role, token, expires in keys:
            label = tk.Label(challenge_row, text=f"复制 {role} 换绑码", bg=bg_soft,
                             fg=fg_accent, font=font_small, padx=8, pady=4, cursor="hand2")
            label.bind("<Button-1>", lambda _e, t=token, exp=expires: _copy_challenge(t, exp))
            label.pack(side=tk.LEFT, padx=(0, 6), pady=(0, 6))

    def _render_pending() -> None:
        nonlocal pending_index, displayed_key, details_open, last_rendered_key, last_rendered_details, last_batch_list_sig, render_error_active
        _render_challenges()
        items = _unified_pending_items()
        challenge_active = len(items) == 0 and bool(challenge_text and challenge_expires > time.time())

        if not items and not challenge_active:
            _cancel_gestures()
            pager_row.pack_forget()
            batch_list_wrap.pack_forget()
            card_box.pack_forget()
            empty_box.pack(expand=True, fill=tk.BOTH)
            displayed_key = None
            last_rendered_key = None
            last_rendered_details = None
            last_batch_list_sig = None
            unselected_keys.clear()
            if render_error_active:
                render_error_active = False
                _set_feedback("")
            _render_chrome()
            return

        empty_box.pack_forget()
        if challenge_active:
            _cancel_gestures()
            pager_row.pack_forget()
            batch_list_wrap.pack_forget()
            card_box.pack(fill=tk.BOTH, expand=True)
            card_badge.configure(text="一次性绑定码", bg="#DBEAFE", fg=fg_accent)
            card_time.configure(text="")
            card_title.configure(text="请将下方一次性挑战码提供给待绑定宿主")
            card_summary.configure(text="仅在当前有效期内展示，完成验证或超时后会自动收起。")
            for w in roles_row.winfo_children():
                w.destroy()
            challenge_copy_btn.pack(anchor="w", pady=(0, 8), before=details_toggle_row)
            details_open = True
            details_toggle_btn.configure(text="挑战码内容")
            details_hint_lbl.configure(text="")
            details_wrap.pack(fill=tk.BOTH, expand=True, pady=(6, 0))
            body.configure(state=tk.NORMAL)
            body.delete("1.0", tk.END)
            body.insert(tk.END, challenge_text)
            body.configure(state=tk.DISABLED)
            displayed_key = None
            last_rendered_key = None
            last_rendered_details = None
            last_batch_list_sig = None
            if render_error_active:
                render_error_active = False
                _set_feedback("")
            _render_chrome()
            return

        challenge_copy_btn.pack_forget()
        if len(items) > 1:
            # Unified checklist batch mode: inspect all concurrent pending approvals in one scrollable list and approve in one click.
            try:
                ordered_items = _batch_ordered_items(items)
                live_tokens = [_gesture_lock_token(it, "approve") for it in ordered_items]
                if any(tok is None for tok in live_tokens):
                    raise ValueError("invalid_approval_gesture_token")
                unselected_keys.intersection_update({t for t in live_tokens if t is not None})
                selected_items = [
                    it for it, tok in zip(ordered_items, live_tokens)
                    if tok is not None and tok not in unselected_keys
                ]
                new_key = _batch_gesture_lock_token(selected_items, "approve") if selected_items else ("batch", "empty", len(ordered_items))
                if new_key != displayed_key:
                    _cancel_gestures()
                    details_open = True
                card_box.pack(fill=tk.BOTH, expand=True)
                pager_row.pack_forget()
                card_badge.configure(text=f"合并审批 ({len(ordered_items)} 项)", bg="#DBEAFE", fg=fg_accent)
                card_time.configure(text=f"已选 {len(selected_items)}/{len(ordered_items)}")
                card_title.configure(text=f"当前有 {len(ordered_items)} 项待确认，核对后可一次全部批准")
                card_summary.configure(text="默认全选，可点击下方条目勾选或取消单项；下方汇总列出全部核对明细。")
                for w in roles_row.winfo_children():
                    w.destroy()

                list_sig = tuple(
                    (_gesture_lock_token(it, "approve"), _gesture_lock_token(it, "approve") not in unselected_keys)
                    for it in ordered_items
                )
                if list_sig != last_batch_list_sig:
                    last_batch_list_sig = list_sig
                    for w in batch_list_box.winfo_children():
                        w.destroy()
                    ctrl_row = tk.Frame(batch_list_box, bg=bg_card)
                    ctrl_row.pack(fill=tk.X, pady=(0, _px(4)))
                    all_selected = len(selected_items) == len(ordered_items)
                    toggle_all_btn = tk.Label(
                        ctrl_row,
                        text="取消全选" if all_selected else "全选全部",
                        bg=bg_soft,
                        fg=fg_accent,
                        font=font_small,
                        padx=_px(8),
                        pady=_px(2),
                        cursor="hand2",
                    )

                    def _toggle_all(_e=None, currently_all=all_selected, all_toks=[_gesture_lock_token(it, "approve") for it in ordered_items]):
                        if decision_in_flight:
                            return
                        _cancel_gestures()
                        if currently_all:
                            for t in all_toks:
                                if t is not None:
                                    unselected_keys.add(t)
                        else:
                            unselected_keys.clear()
                        _render_pending()

                    toggle_all_btn.bind("<Button-1>", _toggle_all)
                    toggle_all_btn.pack(side=tk.LEFT)

                    for it in ordered_items:
                        vm_i = _card_kind_and_copy(it, policies)
                        tok_i = _gesture_lock_token(it, "approve")
                        is_sel = tok_i is not None and tok_i not in unselected_keys
                        row_bg = "#EFF6FF" if is_sel else bg_soft
                        row_f = tk.Frame(
                            batch_list_box,
                            bg=row_bg,
                            highlightthickness=1,
                            highlightbackground="#BFDBFE" if is_sel else border_subtle,
                            padx=_px(8),
                            pady=_px(4),
                            cursor="hand2",
                        )
                        row_f.pack(fill=tk.X, pady=(0, _px(4)))
                        chk_lbl = tk.Label(
                            row_f,
                            text="☑" if is_sel else "☐",
                            bg=row_bg,
                            fg=fg_accent if is_sel else fg_muted,
                            font=font_body,
                        )
                        chk_lbl.pack(side=tk.LEFT, padx=(0, _px(6)))
                        bdg_lbl = tk.Label(
                            row_f,
                            text=str(vm_i["badge"]),
                            bg="#DBEAFE" if is_sel else bg_card,
                            fg=fg_accent if is_sel else fg_secondary,
                            font=font_small,
                            padx=_px(6),
                            pady=_px(1),
                        )
                        bdg_lbl.pack(side=tk.LEFT, padx=(0, _px(6)))
                        ttl_txt = _approval_preview(str(vm_i["title"] or ""), 34)
                        ttl_lbl = tk.Label(
                            row_f,
                            text=ttl_txt,
                            bg=row_bg,
                            fg=fg_primary if is_sel else fg_muted,
                            font=font_small,
                            anchor="w",
                        )
                        ttl_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

                        def _toggle_one(_e=None, target_tok=tok_i):
                            if decision_in_flight or target_tok is None:
                                return
                            _cancel_gestures()
                            if target_tok in unselected_keys:
                                unselected_keys.remove(target_tok)
                            else:
                                unselected_keys.add(target_tok)
                            _render_pending()

                        for widget in (row_f, chk_lbl, bdg_lbl, ttl_lbl):
                            widget.bind("<Button-1>", _toggle_one)

                if not batch_list_wrap.winfo_manager():
                    batch_list_wrap.pack(fill=tk.X, pady=(0, _px(6)), before=details_toggle_row)
                _on_batch_box_configure()

                combined_details: list[tuple[str, str]] = []
                for idx_s, it in enumerate(selected_items, start=1):
                    vm_s = _card_kind_and_copy(it, policies)
                    combined_details.append((f"[{idx_s}/{len(selected_items)}] {vm_s['badge']}", str(vm_s["title"] or "")))
                    if vm_s.get("summary"):
                        combined_details.append(("说明", str(vm_s["summary"])))
                    for k_d, v_d in vm_s["details"]:
                        combined_details.append((k_d, v_d))
                    if idx_s < len(selected_items):
                        combined_details.append(("────────", "────────────────"))

                if (last_rendered_key != new_key) or (last_rendered_details != combined_details):
                    body.configure(state=tk.NORMAL)
                    body.delete("1.0", tk.END)
                    if not combined_details:
                        body.insert(tk.END, "请先在上方勾选至少一项待确认单。")
                    else:
                        for idx_d, (k_d, v_d) in enumerate(combined_details):
                            if idx_d > 0:
                                body.insert(tk.END, "\n")
                            body.insert(tk.END, f"{k_d}  ", "key")
                            body.insert(tk.END, f"{v_d}")
                    body.configure(state=tk.DISABLED)
                    body.yview_moveto(0)
                    last_rendered_key = new_key
                    last_rendered_details = list(combined_details)

                details_toggle_btn.configure(text="收起合并核对明细 ▴" if details_open else "查看合并核对明细 ▾")
                if details_open:
                    if not details_wrap.winfo_manager():
                        details_wrap.pack(fill=tk.BOTH, expand=True, pady=(_px(6), 0))
                else:
                    if details_wrap.winfo_manager():
                        details_wrap.pack_forget()
                _render_chrome()
                if details_open:
                    app.update_idletasks()
                    _sync_visible_scroll()
                _sync_approve_visual()
                displayed_key = new_key
                if render_error_active:
                    render_error_active = False
                    _set_feedback("")
            except Exception as exc:
                _cancel_gestures()
                displayed_key = None
                last_rendered_key = None
                last_rendered_details = None
                last_batch_list_sig = None
                render_error_active = True
                batch_list_wrap.pack_forget()
                card_box.pack_forget()
                if footer.winfo_manager():
                    footer.pack_forget()
                    footer_sep.pack_forget()
                safe_err = re.sub(r"[\r\n\t]+", " ", ops_engine._redact_text(str(exc))).strip()[:140]
                _set_feedback(f"审批卡片渲染异常：{safe_err or type(exc).__name__}", fg=fg_danger)
            return

        batch_list_wrap.pack_forget()
        last_batch_list_sig = None
        unselected_keys.clear()
        pending_index = min(max(0, pending_index), len(items) - 1)
        item = items[pending_index]
        try:
            vm = _card_kind_and_copy(item, policies)
            new_key = _gesture_lock_token(item, "approve")
            if new_key is None:
                raise ValueError("invalid_approval_gesture_token")
            if new_key != displayed_key:
                _cancel_gestures()
                details_open = details_required_for_card(item)

            card_box.pack(fill=tk.BOTH, expand=True)
            if len(items) > 1:
                pager_lbl.configure(text=f"第 {pending_index + 1} / {len(items)} 条待确认")
                pager_row.pack(fill=tk.X, pady=(0, _px(8)), before=card_box)
            else:
                pager_row.pack_forget()

            badge_colors = {
                "accept": ("#DCFCE7", fg_success),
                "switch_lead": ("#FEF3C7", "#B45309"),
                "rebind_session": ("#FEF3C7", "#B45309"),
                "provider_switch": ("#FEF3C7", "#B45309"),
            }
            b_bg, b_fg = badge_colors.get(vm["kind"], ("#DBEAFE", fg_accent))
            card_badge.configure(text=vm["badge"], bg=b_bg, fg=b_fg)
            exp_text = ""
            if item.get("_ui_source") == "coordinator" and "expiresAt" in item:
                try:
                    exp_text = datetime.fromtimestamp(float(item["expiresAt"])).strftime("%H:%M")
                except (TypeError, ValueError, OSError, OverflowError):
                    exp_text = ""
            card_time.configure(text=exp_text)
            title = str(vm["title"] or "")
            summary = str(vm["summary"] or "")
            if item.get("draft"):
                title = _approval_preview(title, 24)
                summary = _approval_preview(summary, 26)
            card_title.configure(text=title)
            card_summary.configure(text=summary)

            for w in roles_row.winfo_children():
                w.destroy()
            for r in vm["roles"]:
                is_lead = bool(r.get("is_lead"))
                tk.Label(
                    roles_row,
                    text=str(r.get("name") or ""),
                    bg="#DBEAFE" if is_lead else bg_soft,
                    fg=fg_accent if is_lead else fg_secondary,
                    font=font_small,
                    padx=8,
                    pady=2,
                ).pack(side=tk.LEFT, padx=(0, 6))

            if (last_rendered_key != new_key) or (last_rendered_details != vm["details"]):
                body.configure(state=tk.NORMAL)
                body.delete("1.0", tk.END)
                for idx_d, (k_d, v_d) in enumerate(vm["details"]):
                    if idx_d > 0:
                        body.insert(tk.END, "\n")
                    body.insert(tk.END, f"{k_d}  ", "key")
                    body.insert(tk.END, f"{v_d}")
                body.configure(state=tk.DISABLED)
                body.yview_moveto(0)
                last_rendered_key = new_key
                last_rendered_details = list(vm["details"])
            details_toggle_btn.configure(text="收起核对细节 ▴" if details_open else "查看核对细节 ▾")
            if details_open:
                if not details_wrap.winfo_manager():
                    details_wrap.pack(fill=tk.BOTH, expand=True, pady=(_px(6), 0))
            else:
                if details_wrap.winfo_manager():
                    details_wrap.pack_forget()
            _render_chrome()
            if details_open:
                app.update_idletasks()
                _sync_visible_scroll()
            _sync_approve_visual()
            displayed_key = new_key
            if render_error_active:
                render_error_active = False
                _set_feedback("")
        except Exception as exc:
            _cancel_gestures()
            displayed_key = None
            last_rendered_key = None
            last_rendered_details = None
            pager_row.pack_forget()
            card_box.pack_forget()
            if footer.winfo_manager():
                footer.pack_forget()
                footer_sep.pack_forget()
            render_error_active = True
            safe_err = re.sub(r"[\r\n\t]+", " ", ops_engine._redact_text(str(exc))).strip()[:140]
            _set_feedback(f"审批卡片渲染异常：{safe_err or type(exc).__name__}", fg=fg_danger)

    def _render_history() -> None:
        for fk, fbtn in filter_buttons.items():
            active = history_filter == fk
            fbtn.configure(
                bg=fg_primary if active else bg_card,
                fg="#FFFFFF" if active else fg_muted,
            )
        if selected_history is not None:
            filter_row.pack_forget()
            hist_list_row.pack_forget()
            hist_detail_frame.pack(expand=True, fill=tk.BOTH)
            hist_detail_text.configure(state=tk.NORMAL)
            hist_detail_text.delete("1.0", tk.END)
            hist_detail_text.insert(tk.END, f"{selected_history.get('title', '')}\n\n", "title")
            hist_detail_text.insert(tk.END, f"状态：{selected_history.get('outcome_label', '')}\n")
            hist_detail_text.insert(tk.END, f"类型：{selected_history.get('kind_label', '')}\n")
            hist_detail_text.insert(tk.END, f"时间：{_format_history_ts(selected_history.get('decided_at') or selected_history.get('created_at'))}\n\n")
            hist_detail_text.insert(tk.END, f"{selected_history.get('summary', '')}\n\n")
            for mk, mv in (selected_history.get("meta") or {}).items():
                hist_detail_text.insert(tk.END, f"{mk}  ", "key")
                hist_detail_text.insert(tk.END, f"{mv}\n")
            hist_detail_text.configure(state=tk.DISABLED)
            _render_chrome()
            return

        hist_detail_frame.pack_forget()
        filter_row.pack(fill=tk.X, pady=(0, 10))
        hist_list_row.pack(expand=True, fill=tk.BOTH)
        for child in hist_list_inner.winfo_children():
            child.destroy()

        rows = _filter_history_items(history_items, history_filter)
        if not rows:
            tk.Label(hist_list_inner, text="暂无符合条件的历史记录", bg=bg_page, fg=fg_muted, font=font_body).pack(pady=48)
        else:
            for row in rows:
                item_card = tk.Frame(
                    hist_list_inner, bg=bg_card, highlightthickness=1, highlightbackground=border_subtle, padx=12, pady=10, cursor="hand2"
                )
                item_card.pack(fill=tk.X, pady=(0, 8))
                top_r = tk.Frame(item_card, bg=bg_card)
                top_r.pack(fill=tk.X)
                out_k = row.get("outcome", "")
                tag_bg, tag_fg = (
                    ("#DCFCE7", fg_success) if out_k in ("approved", "used")
                    else ("#FEE2E2", fg_danger) if out_k == "rejected"
                    else (bg_soft, fg_muted)
                )
                tk.Label(top_r, text=str(row.get("title") or ""), bg=bg_card, fg=fg_primary, font=font_body, anchor="w").pack(side=tk.LEFT, fill=tk.X, expand=True)
                tk.Label(top_r, text=str(row.get("outcome_label") or ""), bg=tag_bg, fg=tag_fg, font=font_small, padx=7, pady=1).pack(side=tk.RIGHT)
                sub_txt = f"{row.get('kind_label', '')} · {_format_history_ts(row.get('decided_at') or row.get('created_at'))}"
                tk.Label(item_card, text=sub_txt, bg=bg_card, fg=fg_muted, font=font_small, anchor="w").pack(fill=tk.X, pady=(4, 0))

                def _open_row(_e=None, target=row):
                    nonlocal selected_history
                    selected_history = target
                    _render_history()

                for w in (item_card, top_r, *item_card.winfo_children(), *top_r.winfo_children()):
                    w.bind("<Button-1>", _open_row)
        _render_chrome()

    def _toggle_details(_e=None):
        nonlocal details_open
        details_open = not details_open
        _render_pending()

    details_toggle_btn.bind("<Button-1>", _toggle_details)

    def _prev_card(_e=None):
        nonlocal pending_index
        if decision_in_flight:
            return
        if pending_index > 0:
            _cancel_gestures()
            pending_index -= 1
            _render_pending()

    def _next_card(_e=None):
        nonlocal pending_index
        if decision_in_flight:
            return
        items = _unified_pending_items()
        if pending_index < len(items) - 1:
            _cancel_gestures()
            pending_index += 1
            _render_pending()

    prev_card_btn.bind("<Button-1>", _prev_card)
    next_card_btn.bind("<Button-1>", _next_card)

    challenge_copy_btn.bind(
        "<Button-1>",
        lambda _e: (
            app.clipboard_clear(),
            app.clipboard_append(challenge_text),
            app.update(),
            _set_feedback("已复制挑战码"),
        ) if challenge_text else None,
    )

    def _refresh_history():
        nonlocal history_items, history_error_active
        if decision_in_flight:
            if active_tab == "history":
                _render_history()
            return
        merged: list[dict] = []
        fetch_ok = False
        try:
            res = call("approval_history", limit=50, outcome="all")
            if isinstance(res, dict) and res.get("ok") and isinstance(res.get("items"), list):
                merged = list(res["items"])
                fetch_ok = True
        except (OSError, ValueError, TypeError):
            merged = []
        history_items = _merge_local_provider_history(merged, provider_switch_store)
        if not fetch_ok and active_tab == "history":
            history_error_active = True
            _set_feedback("暂时无法读取服务端审批历史", fg=fg_danger)
        elif fetch_ok and history_error_active:
            history_error_active = False
            _set_feedback("")
        if active_tab == "history":
            _render_history()

    def _switch_tab(next_tab: str) -> None:
        nonlocal active_tab, selected_history, history_error_active
        if active_tab == next_tab:
            return
        _cancel_gestures()
        active_tab = next_tab
        if next_tab == "history":
            selected_history = None
            _refresh_history()
            _render_history()
        else:
            if history_error_active:
                history_error_active = False
                if not render_error_active and not poll_error_active and not decision_in_flight:
                    _set_feedback("")
            _render_pending()

    pending_tab_btn.bind("<Button-1>", lambda _e: _switch_tab("pending"))
    history_tab_btn.bind("<Button-1>", lambda _e: _switch_tab("history"))
    hist_back_btn.bind("<Button-1>", lambda _e: (_set_selected_history(None)))

    def _set_selected_history(val):
        nonlocal selected_history
        selected_history = val
        _render_history()

    for fk, fbtn in filter_buttons.items():
        fbtn.bind("<Button-1>", lambda _e, target=fk: _set_history_filter(target))

    def _set_history_filter(val: str) -> None:
        nonlocal history_filter
        history_filter = val
        _render_history()

    def refresh(*, hide_delay_ms: int = 400):
        nonlocal active_switch_request, challenge_text, challenge_expires
        if provider_switch_store is not None:
            try:
                pending_sw = provider_switch_store.list_items(status="pending_approval")
                verified_sw = None
                fallback_sw = None
                for cand in pending_sw:
                    cand_ok = cc_switch_engine.verify_switch_request_against_db(
                        cand, cc_switch_dir=cc_switch_dir, home_dir=home_dir,
                    )
                    if cand_ok is None:
                        continue
                    if fallback_sw is None:
                        fallback_sw = cand_ok
                    if sleep_ctrl.enabled:
                        probe_sw = {k: cand_ok[k] for k in _PROVIDER_SWITCH_ALLOWLIST if k in cand_ok}
                        probe_sw["_ui_source"] = "local_provider_switch"
                        if sleep_ctrl.is_suppressed(probe_sw):
                            continue
                    verified_sw = cand_ok
                    break
                active_switch_request = verified_sw if verified_sw is not None else fallback_sw
            except Exception:
                active_switch_request = None
        active_challenges.clear()
        challenge_text, challenge_expires = "", 0.0
        try:
            result = call("approval_pending")
            if isinstance(result, dict) and result.get("ok"):
                cards[:] = validated_pending_cards(result)
                for item in result.get("rebindChallenges", []):
                    if (isinstance(item, dict) and item.get("role") in ("antigravity", "kimicode", "kimiwork")
                            and re.fullmatch("[a-f0-9]{64}", str(item.get("challenge") or ""))
                            and type(item.get("expiresAt")) in (int, float)
                            and time.time() < item["expiresAt"] <= time.time() + 900):
                        active_challenges.append(item)
                if active_challenges:
                    challenge_text = active_challenges[0]["challenge"]
                    challenge_expires = active_challenges[0]["expiresAt"]
            else:
                cards.clear()
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            cards.clear()
        try:
            if active_tab == "pending":
                _render_pending()
            else:
                _refresh_history()
        finally:
            _apply_presentation(delay_ms=hide_delay_ms)
        if sleep_ctrl.enabled:
            _sync_sleep_ui()
            if not decision_in_flight:
                _maybe_auto_approve_sleep()

    start_errors = {
        "readonly_mount_sync_timeout": "依赖镜像同步超时，审批仍待处理",
        "readonly_mount_source_changed": "依赖内容已变化，请重新生成审批蓝图",
        "readonly_mount_source_unverified": "只读依赖来源未通过校验",
        "readonly_mount_mirror_changed": "受保护依赖镜像身份已变化",
        "readonly_mount_digest_mismatch": "受保护依赖内容与批准摘要不一致，请重新生成蓝图",
        "active_write_paths_conflict": "写域与另一单冲突，请调整分工",
        "max_active_tasks_reached": "活跃任务已达上限，请等当前任务收尾",
        "desktop_role_busy": "同一桌面端已有任务占用",
        "task_paused": "有任务暂停待核，暂不能起跑",
        "unconfirmed_write_lock": "有写锁尚待独立确认，暂不能起跑",
    }

    def _finish_coordinator_decision(result, comm_error: bool) -> None:
        nonlocal decision_in_flight, challenge_text, challenge_expires, history_error_active
        decision_in_flight = False
        history_error_active = False
        try:
            if not app.winfo_exists():
                return
            approve_btn.configure(text="批准")
            reject_btn.configure(text="拒绝", cursor="hand2")
        except tk.TclError:
            return
        if comm_error:
            _set_feedback("连接中断，结果待核对，请查看历史记录", fg=fg_danger)
            _sync_approve_visual()
            return
        if isinstance(result, dict) and result.get("challenge") and result.get("expiresAt"):
            challenge_text = str(result["challenge"])
            challenge_expires = float(result["expiresAt"])
        st = result.get("state") if isinstance(result, dict) else ""
        if st == "queued":
            pos = result.get("position")
            _set_feedback(f"已批准并排队（第 {pos} 位）" if isinstance(pos, int) and pos > 0 else "已批准并排队")
        elif st == "rejected":
            _set_feedback("已拒绝并记入历史")
        elif st in ("approved", "committed", "issued", "used"):
            _set_feedback("已批准并记入历史")
        elif isinstance(result, dict) and result.get("code"):
            code = result["code"]
            _set_feedback(f"未生效：{start_errors.get(code, code)}")
        else:
            _set_feedback("")
        refresh(hide_delay_ms=1800)

    def _confirm_decision(binding, decision, cancel=None):
        # Each poll releases the coordinator's single pipe listener between requests.
        from trisession.readonly_mounts import SYNC_SECONDS

        until = time.monotonic() + SYNC_SECONDS + 15
        while True:
            result = call("approval_decide", **binding, decision=decision)
            if not isinstance(result, dict) or result.get("state") != "readonly_mount_preparing":
                return result
            if time.monotonic() >= until:
                return {"ok": False, "code": "readonly_mount_sync_timeout"}
            if cancel is not None:
                if cancel.wait(.4):
                    return {"ok": False, "code": "approval_cancelled"}
            else:
                time.sleep(.4)

    def _decide_item(item: dict, decision: str) -> None:
        nonlocal active_policy_request, active_switch_request, decision_in_flight
        if decision_in_flight:
            return
        if decision == "approve":
            viewed = approval_details_viewed(
                item,
                _details_visible_end(),
                details_open=details_open,
            )
            if not viewed:
                _set_feedback("请先展开并滚动查看核对细节后再批准")
                return
        if _is_local_policy_item(item):
            if decision == "approve":
                reply = activate_policy_change(call, item.get("target_policy"))
                _set_feedback("审批策略已生效" if reply.get("ok") else "策略切换未生效")
            else:
                _set_feedback("已拒绝本次策略调整")
            active_policy_request = None
            refresh(hide_delay_ms=1500)
            return
        if _is_local_provider_switch_item(item):
            try:
                decide_provider_switch(
                    provider_switch_store,
                    item,
                    decision,
                    cc_switch_dir=cc_switch_dir,
                    home_dir=home_dir,
                    require_high_il=True,
                )
                _set_feedback("已确认配置切换（已备份原文件）" if decision == "approve" else "已拒绝配置切换")
            except Exception as exc:
                safe_err = re.sub(r"[\r\n\t]+", " ", ops_engine._redact_text(str(exc))).strip()[:140]
                _set_feedback(f"操作失败：{safe_err or type(exc).__name__}")
            active_switch_request = None
            refresh(hide_delay_ms=1500)
            return

        binding = {"request_id": item["requestId"], "displayed_digest": item["displayedDigest"]}
        decision_in_flight = True
        _cancel_gestures()
        if decision == "approve":
            approve_btn.configure(text="处理中…", bg="#93C5FD", cursor="arrow")
            reject_btn.configure(cursor="arrow")
            _set_feedback("正在提交审批并准备工作区，请稍候…")
        else:
            reject_btn.configure(text="处理中…", cursor="arrow")
            approve_btn.configure(bg="#93C5FD", cursor="arrow")
            _set_feedback("正在提交拒绝记录…")

        local_q: queue.SimpleQueue = queue.SimpleQueue()

        def _worker() -> None:
            res = None
            comm_err = False
            try:
                res = _confirm_decision(binding, decision)
            except (OSError, ValueError):
                try:
                    res = call("approval_decide", **binding, decision="status")
                except Exception:
                    comm_err = True
            except Exception:
                comm_err = True
            finally:
                local_q.put((res, comm_err))

        def _poll_decision_result() -> None:
            try:
                res, comm_err = local_q.get_nowait()
            except queue.Empty:
                if decision_in_flight:
                    try:
                        app.after(50, _poll_decision_result)
                    except tk.TclError:
                        pass
                return
            _finish_coordinator_decision(res, comm_err)

        try:
            threading.Thread(target=_worker, name="teamup-approval-decide", daemon=True).start()
        except Exception:
            _finish_coordinator_decision(None, True)
            return
        app.after(50, _poll_decision_result)

    def _finish_batch_decision(
        outcomes: list[tuple[str, str, str]],
        decision: str,
        clear_policy: bool,
        clear_switch: bool,
        new_challenge: tuple[str, float] | None,
        *,
        auto_sleep: bool = False,
        sleep_epoch: int | None = None,
        token_outcomes: list[tuple[tuple | None, str]] | None = None,
    ) -> None:
        nonlocal active_policy_request, active_switch_request, decision_in_flight, challenge_text, challenge_expires, history_error_active
        decision_in_flight = False
        history_error_active = False
        if clear_policy:
            active_policy_request = None
        if clear_switch:
            active_switch_request = None
        if new_challenge is not None:
            challenge_text, challenge_expires = new_challenge
        same_sleep_session = bool(
            auto_sleep and sleep_ctrl.enabled and sleep_epoch is not None and sleep_epoch == sleep_ctrl.epoch
        )
        if same_sleep_session and token_outcomes:
            approved_now, failed_now = sleep_ctrl.record_outcomes(token_outcomes)
        else:
            approved_now = sum(1 for _, st, _ in outcomes if st == "approved")
            failed_now = sum(1 for _, st, _ in outcomes if st not in ("approved", "rejected"))
        try:
            if not app.winfo_exists():
                return
            approve_btn.configure(text="批准")
            reject_btn.configure(text="拒绝", cursor="hand2")
            _sync_sleep_ui()
        except tk.TclError:
            return
        if auto_sleep and not same_sleep_session:
            if approved_now > 0:
                _set_feedback(f"已关闭睡觉模式（中止前已完成 {approved_now} 项）")
        elif same_sleep_session and failed_now == 0 and approved_now > 0:
            summary_msg = f"🌙 睡觉模式已自动批复 {approved_now} 项（累计 {sleep_ctrl.auto_approved_count} 单）"
            _set_feedback(summary_msg, fg="#3730A3")
        else:
            summary_msg = _summarize_batch_outcomes(outcomes, decision)
            has_err = any(st not in ("approved", "rejected") for _, st, _ in outcomes)
            _set_feedback(summary_msg, fg=fg_danger if has_err else fg_accent)
        refresh(hide_delay_ms=1800)

    def _decide_batch(selected_items: list[dict], decision: str, *, auto_sleep: bool = False) -> None:
        nonlocal decision_in_flight
        if decision_in_flight or not selected_items:
            return
        sleep_epoch: int | None = None
        sleep_cancel: threading.Event | None = None
        if auto_sleep:
            if decision != "approve" or not sleep_ctrl.enabled:
                return
            sleep_epoch = sleep_ctrl.epoch
            sleep_cancel = sleep_ctrl.cancel_event
        elif decision == "approve":
            if not _batch_details_viewed(selected_items, _details_visible_end(), details_open=details_open):
                _set_feedback("请先滚动查看完整合并核对明细后再一次批准")
                return
        ordered = _batch_ordered_items(selected_items)
        ordered_tokens = [_gesture_lock_token(it, "approve") for it in ordered]
        decision_in_flight = True
        _cancel_gestures()
        verb = "批准" if decision == "approve" else "拒绝"
        approve_btn.configure(
            text=f"自动批复中 ({len(ordered)})…" if auto_sleep else f"批量处理中 ({len(ordered)})…",
            bg="#93C5FD",
            cursor="arrow",
        )
        reject_btn.configure(cursor="arrow")
        _set_feedback(
            f"🌙 睡觉模式：正在自动批复 {len(ordered)} 项待审单…" if auto_sleep
            else f"正在一次性{verb} {len(ordered)} 项待确认单，请稍候…"
        )

        batch_q: queue.SimpleQueue = queue.SimpleQueue()

        def _worker() -> None:
            outcomes: list[tuple[str, str, str]] = []
            tok_outcomes: list[tuple[tuple | None, str]] = []
            clear_pol = False
            clear_sw = False
            got_challenge: tuple[str, float] | None = None
            try:
                for it, tok_i in zip(ordered, ordered_tokens):
                    if auto_sleep and sleep_cancel is not None and sleep_cancel.is_set():
                        break
                    try:
                        vm_i = _card_kind_and_copy(it, policies)
                        short_t = _approval_preview(str(vm_i.get("title") or it.get("requestId") or ""), 24)
                    except Exception:
                        short_t = str(it.get("requestId") or "待确认单")[:24]
                    if _is_local_policy_item(it):
                        if decision == "approve":
                            try:
                                reply = activate_policy_change(call, it.get("target_policy"))
                                if isinstance(reply, dict) and reply.get("ok"):
                                    clear_pol = True
                                    outcomes.append((short_t, "approved", "审批策略已生效"))
                                    tok_outcomes.append((tok_i, "approved"))
                                else:
                                    outcomes.append((short_t, "error", "策略切换未生效"))
                                    tok_outcomes.append((tok_i, "error"))
                            except Exception as exc:
                                outcomes.append((short_t, "error", type(exc).__name__))
                                tok_outcomes.append((tok_i, "error"))
                        else:
                            clear_pol = True
                            outcomes.append((short_t, "rejected", "已拒绝本次策略调整"))
                            tok_outcomes.append((tok_i, "rejected"))
                        continue
                    if _is_local_provider_switch_item(it):
                        try:
                            decide_provider_switch(
                                provider_switch_store,
                                it,
                                decision,
                                cc_switch_dir=cc_switch_dir,
                                home_dir=home_dir,
                                require_high_il=True,
                            )
                            clear_sw = True
                            st_val = "approved" if decision == "approve" else "rejected"
                            outcomes.append((
                                short_t,
                                st_val,
                                "已确认配置切换" if decision == "approve" else "已拒绝配置切换",
                            ))
                            tok_outcomes.append((tok_i, st_val))
                        except Exception as exc:
                            safe_e = re.sub(r"[\r\n\t]+", " ", ops_engine._redact_text(str(exc))).strip()[:60]
                            outcomes.append((short_t, "error", safe_e or type(exc).__name__))
                            tok_outcomes.append((tok_i, "error"))
                        continue
                    req_id = it.get("requestId")
                    disp_dig = it.get("displayedDigest")
                    if not req_id or not disp_dig:
                        outcomes.append((short_t, "error", "卡片字段无效"))
                        tok_outcomes.append((tok_i, "error"))
                        continue
                    binding = {"request_id": req_id, "displayed_digest": disp_dig}
                    res = None
                    try:
                        res = _confirm_decision(binding, decision, sleep_cancel if auto_sleep else None)
                    except (OSError, ValueError):
                        try:
                            res = call("approval_decide", **binding, decision="status")
                        except Exception:
                            outcomes.append((short_t, "error", "连接中断"))
                            tok_outcomes.append((tok_i, "error"))
                            continue
                    except Exception:
                        outcomes.append((short_t, "error", "提交异常"))
                        tok_outcomes.append((tok_i, "error"))
                        continue
                    if isinstance(res, dict) and res.get("challenge") and res.get("expiresAt"):
                        try:
                            got_challenge = (str(res["challenge"]), float(res["expiresAt"]))
                        except (TypeError, ValueError):
                            pass
                    st = res.get("state") if isinstance(res, dict) else ""
                    if st in ("approved", "committed", "issued", "used", "queued"):
                        outcomes.append((short_t, "approved", "已批准并记入历史"))
                        tok_outcomes.append((tok_i, "approved"))
                    elif st == "rejected":
                        outcomes.append((short_t, "rejected", "已拒绝并记入历史"))
                        tok_outcomes.append((tok_i, "rejected"))
                    else:
                        code = str(res.get("code") or st or "未生效") if isinstance(res, dict) else "未生效"
                        outcomes.append((short_t, "error", start_errors.get(code, code)))
                        tok_outcomes.append((tok_i, "error"))
            except Exception as exc:
                outcomes.append(("批量提交", "error", type(exc).__name__))
                for rem_tok in ordered_tokens[len(tok_outcomes):]:
                    tok_outcomes.append((rem_tok, "error"))
            finally:
                batch_q.put((outcomes, decision, clear_pol, clear_sw, got_challenge, tok_outcomes))

        def _poll_batch_result() -> None:
            try:
                outs, dec, cp, cs, ch, tok_outs = batch_q.get_nowait()
            except queue.Empty:
                if decision_in_flight:
                    try:
                        app.after(50, _poll_batch_result)
                    except tk.TclError:
                        pass
                return
            _finish_batch_decision(
                outs, dec, cp, cs, ch,
                auto_sleep=auto_sleep, sleep_epoch=sleep_epoch, token_outcomes=tok_outs,
            )

        try:
            threading.Thread(target=_worker, name="teamup-approval-batch-decide", daemon=True).start()
        except Exception:
            _finish_batch_decision(
                [("批量提交", "error", "线程启动失败")],
                decision,
                False,
                False,
                None,
                auto_sleep=auto_sleep,
                sleep_epoch=sleep_epoch,
                token_outcomes=[(t, "error") for t in ordered_tokens],
            )
            return
        app.after(50, _poll_batch_result)

    def _maybe_auto_approve_sleep() -> None:
        if not sleep_ctrl.enabled or decision_in_flight:
            return
        items = _unified_pending_items()
        actionable = sleep_ctrl.filter_actionable(items)
        if not actionable:
            return
        _decide_batch(actionable, "approve", auto_sleep=True)

    def _toggle_sleep_mode(target: bool | None = None) -> None:
        _cancel_gestures()
        if target is None:
            sleep_ctrl.toggle()
        else:
            sleep_ctrl.set_enabled(target)
        _sync_sleep_ui()
        if sleep_ctrl.enabled:
            _set_feedback("🌙 已开启睡觉模式：部分成功的终验等待人工审阅", fg="#3730A3")
            _maybe_auto_approve_sleep()
        else:
            if decision_in_flight:
                try:
                    approve_btn.configure(text="正在中止自动批复…")
                except tk.TclError:
                    pass
                _set_feedback("已关闭睡觉模式，正在中止剩余自动批复…")
            else:
                _set_feedback("已关闭睡觉模式，恢复人工逐项审批")
                _sync_approve_visual()

    def _matches_displayed(item: dict | None) -> bool:
        return (
            not decision_in_flight
            and displayed_key is not None
            and item is not None
            and _gesture_lock_token(item, "approve") == displayed_key
        )

    def _matches_displayed_batch(selected: list[dict]) -> bool:
        return (
            not decision_in_flight
            and displayed_key is not None
            and bool(selected)
            and _batch_gesture_lock_token(selected, "approve") == displayed_key
        )

    def _on_press_approve(_event):
        items = _unified_pending_items()
        if len(items) > 1:
            selected = _selected_pending_items()
            if not _matches_displayed_batch(selected):
                mouse.cancel()
                return
            mouse.press(_batch_gesture_lock_token(selected, "approve"))
            return
        item = _active_item()
        if not _matches_displayed(item):
            mouse.cancel()
            return
        mouse.press(_gesture_lock_token(item, "approve"))

    def _on_release_approve(event):
        inside = 0 <= event.x < approve_btn.winfo_width() and 0 <= event.y < approve_btn.winfo_height()
        items = _unified_pending_items()
        if len(items) > 1:
            selected = _selected_pending_items()
            tok = _batch_gesture_lock_token(selected, "approve") if (inside and _matches_displayed_batch(selected)) else None
            if mouse.release(tok) and selected:
                _decide_batch(selected, "approve")
            return
        item = _active_item()
        tok = _gesture_lock_token(item, "approve") if (inside and _matches_displayed(item)) else None
        if mouse.release(tok) and item is not None:
            _decide_item(item, "approve")

    def _on_press_reject(_event):
        items = _unified_pending_items()
        if len(items) > 1:
            selected = _selected_pending_items()
            if not _matches_displayed_batch(selected):
                reject_mouse.cancel()
                return
            reject_mouse.press(_batch_gesture_lock_token(selected, "reject"))
            return
        item = _active_item()
        if not _matches_displayed(item):
            reject_mouse.cancel()
            return
        reject_mouse.press(_gesture_lock_token(item, "reject"))

    def _on_release_reject(event):
        inside = 0 <= event.x < reject_btn.winfo_width() and 0 <= event.y < reject_btn.winfo_height()
        items = _unified_pending_items()
        if len(items) > 1:
            selected = _selected_pending_items()
            tok = _batch_gesture_lock_token(selected, "reject") if (inside and _matches_displayed_batch(selected)) else None
            if reject_mouse.release(tok) and selected:
                _decide_batch(selected, "reject")
            return
        item = _active_item()
        tok = _gesture_lock_token(item, "reject") if (inside and _matches_displayed(item)) else None
        if reject_mouse.release(tok) and item is not None:
            _decide_item(item, "reject")

    approve_btn.bind("<ButtonPress-1>", _on_press_approve)
    approve_btn.bind("<ButtonRelease-1>", _on_release_approve)
    approve_btn.bind("<Leave>", lambda _e: mouse.cancel())
    approve_btn.bind("<KeyPress>", lambda _e: "break")

    reject_btn.bind("<ButtonPress-1>", _on_press_reject)
    reject_btn.bind("<ButtonRelease-1>", _on_release_reject)
    reject_btn.bind("<Leave>", lambda _e: reject_mouse.cancel())
    reject_btn.bind("<KeyPress>", lambda _e: "break")

    def _on_press_sleep_partial(_event):
        if sleep_ctrl.enabled and not decision_in_flight:
            sleep_mouse.press(("sleep_mode", "partial", sleep_ctrl.pause_on_partial_success))
        return "break"

    def _on_release_sleep_partial(event):
        inside = 0 <= event.x < sleep_partial.winfo_width() and 0 <= event.y < sleep_partial.winfo_height()
        token = ("sleep_mode", "partial", sleep_ctrl.pause_on_partial_success)
        if sleep_mouse.release(token if inside and not decision_in_flight else None) and sleep_ctrl.enabled:
            sleep_ctrl.pause_on_partial_success = not sleep_ctrl.pause_on_partial_success
            _sync_sleep_ui()
            _maybe_auto_approve_sleep()
        return "break"

    sleep_partial.bind("<ButtonPress-1>", _on_press_sleep_partial)
    sleep_partial.bind("<ButtonRelease-1>", _on_release_sleep_partial)
    sleep_partial.bind("<Leave>", lambda _e: sleep_mouse.cancel())
    sleep_partial.bind("<KeyPress>", lambda _e: "break")

    def _on_press_sleep(_event):
        sleep_mouse.press(("sleep_mode", "toggle", sleep_ctrl.enabled))

    def _on_release_sleep(event):
        inside = 0 <= event.x < sleep_btn.winfo_width() and 0 <= event.y < sleep_btn.winfo_height()
        tok = ("sleep_mode", "toggle", sleep_ctrl.enabled) if inside else None
        if sleep_mouse.release(tok):
            _toggle_sleep_mode()

    def _on_press_sleep_off(_event):
        sleep_mouse.press(("sleep_mode", "off"))

    def _on_release_sleep_off(event):
        inside = 0 <= event.x < sleep_off_btn.winfo_width() and 0 <= event.y < sleep_off_btn.winfo_height()
        tok = ("sleep_mode", "off") if inside else None
        if sleep_mouse.release(tok):
            _toggle_sleep_mode(False)

    sleep_btn.bind("<ButtonPress-1>", _on_press_sleep)
    sleep_btn.bind("<ButtonRelease-1>", _on_release_sleep)
    sleep_btn.bind("<Leave>", lambda _e: sleep_mouse.cancel())
    sleep_btn.bind("<KeyPress>", lambda _e: "break")

    sleep_off_btn.bind("<ButtonPress-1>", _on_press_sleep_off)
    sleep_off_btn.bind("<ButtonRelease-1>", _on_release_sleep_off)
    sleep_off_btn.bind("<Leave>", lambda _e: sleep_mouse.cancel())
    sleep_off_btn.bind("<KeyPress>", lambda _e: "break")

    app.bind("<FocusOut>", lambda _e: _cancel_gestures(), add="+")
    app.bind("<Unmap>", lambda _e: _cancel_gestures(), add="+")

    if auto_hide_when_idle:
        collapse_btn.bind("<Button-1>", lambda _e: dismiss_to_taskbar())
        app.protocol("WM_DELETE_WINDOW", dismiss_to_taskbar)

        def _on_map(_event=None):
            if _event is not None and _event.widget is not app:
                return
            if not expecting_programmatic_show and presenter._seen_cards is not None:
                try:
                    if app.state() == "normal":
                        _cancel_hide_timer()
                        presenter.mark_user_restored()
                except Exception:
                    pass

        app.bind("<Map>", _on_map, add="+")

    def _handle_focus_event(_event=None):
        presenter.mark_user_restored()
        _show_window_now()

    app.bind("<<TeamUpFocus>>", _handle_focus_event, add="+")

    def poll():
        nonlocal poll_error_active
        try:
            if not decision_in_flight:
                refresh()
                if poll_error_active:
                    poll_error_active = False
                    if not render_error_active and not history_error_active:
                        _set_feedback("")
        except tk.TclError:
            return
        except Exception as exc:
            poll_error_active = True
            safe_err = re.sub(r"[\r\n\t]+", " ", ops_engine._redact_text(str(exc))).strip()[:140]
            try:
                _set_feedback(f"审批刷新异常：{safe_err or type(exc).__name__}", fg=fg_danger)
            except tk.TclError:
                return
        finally:
            try:
                app.after(1500, poll)
            except tk.TclError:
                pass

    app.update_idletasks()
    hwnd = _top_level_hwnd(app)
    apply_win11_dwm(hwnd, dark_caption=False)
    published_registration = None
    if registration_path is not None and os.name == "nt":
        try:
            reg = build_window_registration(
                hwnd=hwnd,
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
