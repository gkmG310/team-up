"""Local approval UI. Run from a protected install as the registered confirmation user."""
from __future__ import annotations

import argparse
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
from trisession.admin_auth import (  # noqa: E402
    call_admin_pipe, get_current_windows_token_identity, load_coordinator_client,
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
    return run_window(call, manual_binding=args.same_desktop_high
                      and descriptor.get("deployment_id", "").startswith("DEP-SIX-PROD-"))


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


def run_window(call, *, manual_binding=False) -> int:
    import tkinter as tk
    from tkinter import ttk

    app = tk.Tk()
    app.title("Team up · 人工确认")
    app.geometry("700x470")
    frame = ttk.Frame(app, padding=16)
    frame.pack(expand=True, fill=tk.BOTH)
    status = tk.StringVar(value="等待读取")
    ttk.Label(frame, textvariable=status).pack(anchor=tk.W)
    feedback = tk.StringVar()
    policies = {"strict": "严格审查", "default": "默认", "auto": "Auto", "turbo": "Turbo 极速"}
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
        nonlocal start_will_queue
        try:
            result = call("approval_pending")
            if isinstance(result, dict) and result.get("ok") is True:
                updated = validated_pending_cards(result)
                start_will_queue = result.get("startWillQueue") is True
                status.set(f"待确认 {len(updated)} 项")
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
            try:
                reply = call("approval_set_policy", policy=policy)
                if reply.get("ok") is True and reply.get("approvalPolicy") == policy:
                    current_policy.set("当前 " + policies[policy])
                    feedback.set("策略已保存，适用于随后提出的新任务。")
                else:
                    feedback.set("当前审批策略未修改")
            except (OSError, ValueError, TypeError):
                feedback.set("无法验证或连接协调器")

        for policy, title in policies.items():
            label = tk.Label(policy_controls, text=title, relief="raised", padx=8, takefocus=False)
            label.pack(side=tk.LEFT, padx=(0, 4))
            label.bind("<ButtonPress-1>", lambda _event, p=policy: policy_mouse.press(p))
            label.bind("<ButtonRelease-1>", lambda event, p=policy, widget=label: set_policy(event, p, widget))
            label.bind("<Leave>", lambda _event: policy_mouse.cancel())
        app.bind("<FocusOut>", lambda _event: policy_mouse.cancel(), add="+")
        app.bind("<Unmap>", lambda _event: policy_mouse.cancel(), add="+")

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

    entries.focus_set()
    poll()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
