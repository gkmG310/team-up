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
import time
from uuid import uuid4

INSTALL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(INSTALL_ROOT / "src"))
from trisession import ops_engine, policy_bridge  # noqa: E402
from trisession.admin_auth import (  # noqa: E402
    call_admin_pipe, get_current_windows_token_identity, load_coordinator_client, verify_protected_path,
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
    if not isinstance(draft, dict) or not required <= draft.keys() <= required | {"baseCommit"}:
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
    register = commands.add_parser("register")
    register.add_argument("--connection-id", required=True)
    register.add_argument("--credential-sha", required=True)
    propose = commands.add_parser("propose")
    propose.add_argument("draft", type=Path)
    args = parser.parse_args()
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
    if args.detach_console and os.name == "nt":
        import ctypes
        ctypes.windll.kernel32.FreeConsole()
    reg_path = args.registration_path
    if (reg_path is None and args.same_desktop_high
            and os.name == "nt" and verify_protected_path(args.config_dir, exact_trust=True)):
        reg_path = args.config_dir / "approval-window.json"
    return run_window(
        call,
        manual_binding=args.same_desktop_high
        and descriptor.get("deployment_id", "").startswith("DEP-SIX-PROD-"),
        registration_path=reg_path,
        require_protected_registration=bool(
            args.same_desktop_high or (token and (token.elevated or token.integrity_level == "High"))
        ),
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
    if require_protected and not verify_protected_path(target.parent, exact_trust=True):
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
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, target)
    if require_protected and not verify_protected_path(target, exact_trust=True):
        raise PermissionError("unprotected registration file")
    return target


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
) -> int:
    import tkinter as tk
    from tkinter import ttk

    app = tk.Tk()
    app.title(policy_bridge.WINDOW_TITLE)
    app.geometry("700x510")
    frame = ttk.Frame(app, padding=16)
    frame.pack(expand=True, fill=tk.BOTH)
    status = tk.StringVar(value="等待读取")
    ttk.Label(frame, textvariable=status).pack(anchor=tk.W)
    ops_line = tk.StringVar(value=format_ops_summary_line(ops_summary) if isinstance(ops_summary, dict) else "")
    ops_label = ttk.Label(frame, textvariable=ops_line)
    if ops_line.get():
        ops_label.pack(anchor=tk.W)
    feedback = tk.StringVar()
    policies = {**policy_bridge.POLICY_LABELS, "default": policy_bridge.POLICY_LABELS["auto"]}
    current_policy = tk.StringVar()
    ttk.Label(frame, textvariable=feedback).pack(anchor=tk.W)
    entries = tk.Listbox(frame, height=5, exportselection=False)
    entries.pack(fill=tk.X, pady=(8, 8))
    details = ttk.Frame(frame)
    details.pack(expand=True, fill=tk.BOTH)
    body = tk.Text(details, height=11, wrap=tk.CHAR, state=tk.DISABLED)
    scroll = ttk.Scrollbar(details, orient=tk.VERTICAL, command=body.yview)
    body.configure(yscrollcommand=scroll.set)
    scroll.pack(side=tk.RIGHT, fill=tk.Y)
    body.pack(side=tk.LEFT, expand=True, fill=tk.BOTH)
    cards: list[dict] = []
    actions = ttk.Frame(frame)
    actions.pack(fill=tk.X, pady=(8, 0))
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

    def selected():
        indices = entries.curselection()
        return cards[indices[0]] if indices else None

    def start_button_label(card):
        approve.configure(text="批准并排队" if card and card.get("draft") and start_will_queue else "批准本次")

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
            if card.get("deploymentId") and card.get("ledgerId"):
                fields += [("部署", card["deploymentId"]), ("账本", card["ledgerId"])]
            if card.get("controlGeneration") is not None and card.get("signerFingerprint"):
                fields += [("主控代次", card["controlGeneration"]), ("签发公钥摘要", card["signerFingerprint"])]
            if card.get("hostCompletion") == "not_verified":
                fields.append(("宿主完成", "未核实"))
            if card.get("rebind"):
                change = card["rebind"]
                fields.extend((("执行端", change["role"]), ("旧会话", change["oldSession"]),
                               ("新会话", change["newSession"]), ("新代次", change["newGeneration"])))
            if card.get("draft"):
                draft = card["draft"]
                policy = card.get("approvalPolicy", "default")
                fields.extend((("任务标题", draft["title"]), ("任务范围", draft["scope"]),
                               ("审批策略", policies.get(policy, "待验证")),
                               ("起跑", "已有任务或排队项时，本单按批准顺序入队。"),
                               ("预授权", "各执行端仅限当前任务的第一次领取和交回。终验另行批准。"),
                               ("宿主证据", "本单已配对的登记证据可使用预授权。"
                                if policy in ("auto", "turbo") else "原会话只有登记证据时另请人工批准。")))
                fields.extend((step["participant"], step["task_role"]) for step in draft["plan"])
                if card.get("baseCommit"):
                    fields.append(("Git 基线", card["baseCommit"]))
            body.insert(tk.END, "\n".join(f"{label}  {value}" for label, value in fields))
            for item in card.get("artifacts", []):
                label = '主控分支' if item['name'] == 'codex' and not item['sha256'] else '工件'
                body.insert(tk.END, f"\n{label}  {item['name']}  {item['sha256']}")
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
        body.configure(state=tk.DISABLED)
        if copy is not None:
            copy.configure(state=tk.NORMAL if show_challenge else tk.DISABLED)
        reject.configure(state=tk.NORMAL if card else tk.DISABLED)
        start_button_label(card)
        approve.configure(relief="raised" if card else "flat",
                          foreground="#15252b" if card else "#6b7377")

    def refresh():
        nonlocal start_will_queue, active_policy_request
        try:
            result = call("approval_pending")
            if isinstance(result, dict) and result.get("ok") is True:
                updated = validated_pending_cards(result)
                start_will_queue = result.get("startWillQueue") is True
                status.set(f"待确认 {len(updated)} 项")
                if isinstance(result.get("opsSummary"), dict):
                    line = format_ops_summary_line(result["opsSummary"])
                    if line:
                        ops_line.set(line)
                        if not ops_label.winfo_manager():
                            ops_label.pack(anchor=tk.W, before=entries)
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
                if updated == cards:
                    start_button_label(selected())
                    if challenge_text and challenge_expires <= time.time() and selected() is None:
                        show()
                    return
                previous = selected()
                previous_key = (previous['requestId'], previous['displayedDigest']) if previous else None
                previous_scroll = body.yview()[0]
                cards[:] = updated
                entries.delete(0, tk.END)
                for card in cards:
                    entries.insert(tk.END, f"{card['taskId']}  ·  {card['tool']}  ·  a{card['attempt']}")
                for index, card in enumerate(cards):
                    if (card['requestId'], card['displayedDigest']) == previous_key:
                        entries.selection_set(index)
                        break
                show()
                if previous_key and displayed_key == previous_key:
                    body.yview_moveto(previous_scroll)
            else:
                status.set("无法读取待审卡")
                cards.clear()
                entries.delete(0, tk.END)
                mouse.cancel()
                show()
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            status.set("无法验证或连接协调器")
            cards.clear()
            entries.delete(0, tk.END)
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
        refresh()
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

    ttk.Button(actions, text="刷新", command=refresh).pack(side=tk.LEFT)
    reject = ttk.Button(actions, text="拒绝", command=lambda: decide("reject"))
    reject.pack(side=tk.RIGHT, padx=(8, 0))
    # A label has no built-in keyboard approval or button command.
    approve = tk.Label(actions, text="批准本次", padx=16, pady=6,
                       borderwidth=1, takefocus=False, highlightthickness=0)
    approve.pack(side=tk.RIGHT)

    if manual_binding:
        policy_controls = ttk.Frame(frame)
        policy_controls.pack(fill=tk.X, before=actions)
        ttk.Label(policy_controls, textvariable=current_policy).pack(side=tk.LEFT, padx=(0, 10))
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
            label = tk.Label(policy_controls, text=title, relief="raised", padx=8, takefocus=False)
            label.pack(side=tk.LEFT, padx=(0, 4))
            label.bind("<ButtonPress-1>", lambda _event, p=policy: policy_mouse.press(p))
            label.bind("<ButtonRelease-1>", lambda event, p=policy, widget=label: set_policy(event, p, widget))
            label.bind("<Leave>", lambda _event: policy_mouse.cancel())

        pending_policy_bar = ttk.Frame(frame)
        pending_policy_bar.pack(fill=tk.X, before=actions, pady=(4, 2))
        ttk.Label(pending_policy_bar, textvariable=pending_policy_var).pack(side=tk.LEFT, padx=(0, 8))
        apply_req_mouse = MouseApproval()
        apply_req_btn = tk.Label(
            pending_policy_bar, text="确认切换档位", relief="raised", padx=8, takefocus=False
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
                feedback.set("已物理确认档位变更，适用于随后提出的新任务。")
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

        binding_controls = ttk.LabelFrame(frame, text="绑定手动端")
        binding_controls.pack(fill=tk.X, before=actions)
        rebind_controls = ttk.LabelFrame(frame, text="更换会话")
        rebind_controls.pack(fill=tk.X, before=actions)
        for role, name in (("kimiwork", "Kimi Work"), ("kimicode", "Kimi Code"), ("antigravity", "Antigravity")):
            ttk.Button(binding_controls, text=name,
                       command=lambda r=role, n=name: issue_binding_challenge(r, n)).pack(side=tk.LEFT)
            ttk.Button(rebind_controls, text=name,
                       command=lambda r=role, n=name: issue_binding_challenge(r, n, rebind=True)).pack(side=tk.LEFT)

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

        ttk.Label(rebind_controls, text="会话 ID").pack(side=tk.LEFT, padx=(8, 2))
        native_target = ttk.Entry(rebind_controls, width=24)
        native_target.pack(side=tk.LEFT)
        for role, name in (("dsh", "DSH"), ("opencode", "OpenCode")):
            ttk.Button(rebind_controls, text=name,
                       command=lambda r=role, n=name: request_native_rebind(r, n)).pack(side=tk.LEFT)
        copy = ttk.Button(actions, text="复制参数", command=copy_challenge, state=tk.DISABLED)
        copy.pack(side=tk.RIGHT)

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
    entries.bind("<<ListboxSelect>>", show)
    def poll():
        refresh()
        app.after(1500, poll)

    app.bind("<<TeamUpFocus>>", lambda _event: bring_window_to_front(app), add="+")
    entries.focus_set()
    app.update_idletasks()
    if registration_path is not None and os.name == "nt":
        try:
            reg = build_window_registration(
                hwnd=_top_level_hwnd(app),
                title=policy_bridge.WINDOW_TITLE,
                registration_path=registration_path,
            )
            write_window_registration(
                reg,
                registration_path,
                require_protected=require_protected_registration,
            )
        except (OSError, ValueError, PermissionError):
            pass
    poll()
    try:
        app.mainloop()
    finally:
        clear_window_registration(registration_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
