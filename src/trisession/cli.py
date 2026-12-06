"""三原会话协作试点：命令行入口（本机、最少依赖）。"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .adapters import SyntheticAdapter, build_registry
from .board import serve
from .core import (EXIT_BLOCKED, EXIT_ERROR, EXIT_REJECTED, EXIT_USAGE, MAX_ATTEMPTS_PER_BRANCH,
                   DomainError, ROLES, SOURCES, Service, digest_file)


def default_root() -> Path:
    env = os.environ.get("TRISESSION_STATE")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "state"


def default_config() -> Path:
    return Path(os.environ.get("TRISESSION_CONFIG") or
                Path(__file__).resolve().parents[2] / "config")


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def read_json(path: str) -> dict[str, Any]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise DomainError("file_unreadable", f"读不到文件：{path}（{exc}）", exit_code=EXIT_USAGE)
    except ValueError as exc:
        raise DomainError("bad_json", f"不是合法 JSON：{path}（{exc}）", exit_code=EXIT_USAGE)
    if not isinstance(value, dict):
        raise DomainError("bad_json", "JSON 顶层必须是对象", exit_code=EXIT_USAGE)
    return value


def read_plan(path: str) -> list[Any]:
    if not path:
        return []
    return read_list(path)


def read_list(path: str) -> list[Any]:
    if not path:
        return []
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise DomainError("file_unreadable", f"读不到文件：{path}（{exc}）", exit_code=EXIT_USAGE)
    except ValueError as exc:
        raise DomainError("bad_json", f"不是合法 JSON：{path}（{exc}）", exit_code=EXIT_USAGE)
    if not isinstance(value, list):
        raise DomainError("bad_json", "期望 JSON 数组", exit_code=EXIT_USAGE)
    return value


def candidate_from_dir(directory: str, commit: str) -> dict[str, str]:
    root = Path(directory)
    if not root.is_dir():
        raise DomainError("candidate_dir_missing", f"候选目录不存在：{root}", exit_code=EXIT_USAGE)
    exes = sorted(root.glob("*.exe"))
    asars = sorted(root.glob("*.asar"))
    if len(exes) != 1 or len(asars) != 1:
        raise DomainError("candidate_files_ambiguous",
                          f"候选目录需各有一个 .exe 与 .asar，实际 exe={len(exes)} asar={len(asars)}",
                          exit_code=EXIT_USAGE)
    return {"commit": commit.strip(), "exe_sha256": digest_file(exes[0]),
            "asar_sha256": digest_file(asars[0]), "exe": exes[0].name, "asar": asars[0].name}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trisession", description="Team up · 多端旧会话协作中台")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--config-dir", default=None)
    parser.add_argument("--source", default=os.environ.get("TRISESSION_SOURCE", "synthetic"),
                        choices=SOURCES, help="real / synthetic（默认 synthetic，真实与合成分开存储）")
    parser.add_argument("--mode", default=os.environ.get("TRISESSION_ADAPTER_MODE", "synthetic"),
                        choices=("synthetic", "native"), help="适配器模式：native 使用原桌面桥接")
    parser.add_argument("--actor", default=None, help="调用角色（默认取当前主控端）")
    parser.add_argument("--control-role", default=os.environ.get("TRISESSION_CONTROL_ROLE", ""),
                        help="显式指定主控端角色（默认读取持久配置或 codex）")
    parser.add_argument("--grant-file", default="", help="受控单次操作授权 JSON 文件路径（真实模式/受控部署使用）")
    parser.add_argument("--coordinator-pipe", default="", help="唯一协调器写入服务命名管道路径（真实模式写入口转发）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="初始化状态库并打印路径")

    bind = sub.add_parser("bind", help="登记某端的宿主、账户、工作区与会话绑定")
    bind.add_argument("--role", required=True, help="会话绑定键（默认与角色同名）")
    bind.add_argument("--host", required=True)
    bind.add_argument("--session-id", required=True)
    bind.add_argument("--title", default="")
    bind.add_argument("--account", default="")
    bind.add_argument("--workspace", default="")
    bind.add_argument("--host-version", default="")
    bind.add_argument("--transport", default="synthetic",
                      choices=("self", "synthetic", "bridge", "mcp-claim", "antigravity-wake"))
    bind.add_argument("--harness", default="", help="Harness 配置名（决定适配器）")
    bind.add_argument("--evidence", default="")
    bind.add_argument("--evidence-path", default="")
    bind.add_argument("--capability", action="append", default=[])
    bind.add_argument("--manifest-hash", default="")
    bind.add_argument("--verified", action="store_true")
    bind.add_argument("--affected", action="append", default=[])
    bind.add_argument("--blocked-reason", default="")

    revoke = sub.add_parser("revoke-binding", help="撤销某端会话绑定（禁止继续领单与交回）")
    revoke.add_argument("--role", required=True)
    revoke.add_argument("--reason", default="manual_revoke")

    task = sub.add_parser("task", help="任务管理")
    task_sub = task.add_subparsers(dest="task_command", required=True)
    create = task_sub.add_parser("create", help="新增主任务（仅当前唯一主控）")
    create.add_argument("--title", required=True)
    create.add_argument("--scope", default="")
    create.add_argument("--candidate", default="")
    create.add_argument("--commit", default="")
    create.add_argument("--exe-sha256", default="")
    create.add_argument("--asar-sha256", default="")
    create.add_argument("--plan", default="", help="派工单 JSON 文件（参与者/Harness/会话/职责/准写范围）")
    create.add_argument("--allow-multiple", action="store_true")
    create.add_argument("--require-plan-confirm", action="store_true",
                        help="开启计划确认闸门：派工前必须先执行 task confirm-plan")
    confirm_plan = task_sub.add_parser("confirm-plan", help="确认指定版本/摘要的任务计划以放行派工（P3 双闸门）")
    confirm_plan.add_argument("--task", required=True)
    confirm_plan.add_argument("--version", type=int, default=None, help="已审阅的计划版本号")
    confirm_plan.add_argument("--digest", default="", help="已审阅的计划摘要（SHA-256）")
    scope = task_sub.add_parser("scope", help="调整范围（仅 Codex，旧审批失效）")
    scope.add_argument("--task", required=True)
    scope.add_argument("--scope", required=True)
    candidate = task_sub.add_parser("candidate", help="更新冻结候选（仅 Codex，旧审批失效）")
    candidate.add_argument("--task", required=True)
    candidate.add_argument("--candidate", required=True)
    candidate.add_argument("--candidate-dir", default="")
    candidate.add_argument("--commit", default="")
    cancel = task_sub.add_parser("cancel", help="登记取消请求（不释放名额）")
    cancel.add_argument("--task", required=True)
    cancel.add_argument("--reason", default="")
    cancel_stop = task_sub.add_parser("cancel-stop", help="确认某端实际停止与子任务停止")
    cancel_stop.add_argument("--task", required=True)
    cancel_stop.add_argument("--role", required=True)
    cancel_stop.add_argument("--attempt", type=int, default=0)
    cancel_stop.add_argument("--evidence", required=True)
    cancel_stop.add_argument("--children-stopped", action="store_true")
    cancel_stop.add_argument("--children-evidence", default="")
    cancel_confirm = task_sub.add_parser("cancel-confirm", help="核对停写后释放名额")
    cancel_confirm.add_argument("--task", required=True)
    cancel_confirm.add_argument("--reason", default="")

    dispatch = sub.add_parser("dispatch", help="向三端派发（默认全部）")
    dispatch.add_argument("--task", required=True)
    dispatch.add_argument("--roles", default="", help="默认派工单全部参与者")
    dispatch.add_argument("--candidate-dir", default="")
    dispatch.add_argument("--isolated-retry-json", default="",
                          help="独立重试请求 JSON 文件，须指定一个角色")
    dispatch.add_argument("--commit", default="")

    poll = sub.add_parser("poll", help="推进排队中的投递与消息")
    poll.add_argument("--task", default="")

    verify = sub.add_parser("verify-delivery", help="投递未知时读回核实")
    verify.add_argument("--task", required=True)
    verify.add_argument("--role", required=True)

    timeout = sub.add_parser("timeout", help="标记超时（停写未确认）")
    timeout.add_argument("--task", required=True)
    timeout.add_argument("--role", required=True)
    timeout.add_argument("--attempt", type=int, default=0)
    timeout.add_argument("--note", default="")

    stop = sub.add_parser("stop-confirm", help="确认旧轮次及子任务已停止后才能开新尝试")
    stop.add_argument("--task", required=True)
    stop.add_argument("--role", required=True)
    stop.add_argument("--attempt", type=int, default=0)
    stop.add_argument("--evidence", required=True)
    stop.add_argument("--children-stopped", action="store_true")
    stop.add_argument("--children-evidence", default="")

    handback = sub.add_parser("handback", help="Agent 交回结果与证据（交回 ≠ 验收）")
    handback.add_argument("--task", required=True)
    handback.add_argument("--role", required=True)
    handback.add_argument("--attempt", type=int, required=True)
    handback.add_argument("--state", required=True, choices=("final", "draft", "failed"))
    handback.add_argument("--summary", required=True)
    handback.add_argument("--ref", action="append", default=[])
    handback.add_argument("--observed", default="")
    handback.add_argument("--candidate-dir", default="")
    handback.add_argument("--commit", default="")
    handback.add_argument("--assertions", default="", help="断言结果 JSON 数组文件")
    handback.add_argument("--evidence", default="", help="证据 JSON 数组文件（含 path/sha256）")
    handback.add_argument("--artifacts", default="", help="工件 JSON 数组文件")
    handback.add_argument("--run-no", type=int, default=0)
    handback.add_argument("--message-ref", dest="message_refs", action="append", default=[],
                          help="交回绑定的消息 ID（可重复；用于逐消息回执因果）")
    handback.add_argument("--receipt-id", default="")

    review = sub.add_parser("review", help="Codex 评审指定尝试与交回（必须显式指定）")
    review.add_argument("--task", required=True)
    review.add_argument("--role", required=True)
    review.add_argument("--decision", required=True, choices=("accept", "reject"))
    review.add_argument("--attempt", type=int, required=True)
    review.add_argument("--handback-id", required=True)
    review.add_argument("--note", default="")
    review.add_argument("--receipt-id", default="")

    accept = sub.add_parser("accept", help="Codex 验收合并整任务")
    accept.add_argument("--task", required=True)
    accept_intent = sub.add_parser("accept-intent", help="独立签发账号读取指定任务的终验待签陈述")
    accept_intent.add_argument("--task", required=True)
    accept.add_argument("--note", default="")
    accept.add_argument("--grant-file", dest="accept_grant_file", default="",
                        help="Codex 单次终验签名授权 JSON 文件路径（真实模式/受控部署强制）")
    accept.add_argument("--grant-json", dest="accept_grant_json", default="",
                        help="Codex 单次终验签名授权 JSON 字符串")
    accept.add_argument("--acceptor-token", default="",
                        help="纯合成无部署夹具兼容凭证（真实模式禁止静态凭证直通）")

    collect = sub.add_parser("collect", help="Codex 自动回收交回物与缺口（只读）")
    collect.add_argument("--task", required=True)

    msg = sub.add_parser("msg", help="跨端上下文消息")
    msg_sub = msg.add_subparsers(dest="msg_command", required=True)
    send = msg_sub.add_parser("send", help="发送问题/证据/摘要")
    send.add_argument("--task", required=True)
    send.add_argument("--from", dest="from_role", required=True)
    send.add_argument("--to", dest="to_role", required=True)
    send.add_argument("--kind", required=True, choices=("question", "answer", "evidence", "summary", "note"))
    send.add_argument("--body", required=True)
    send.add_argument("--ref", action="append", default=[])
    send.add_argument("--msg-id", default="")
    answer = msg_sub.add_parser("answer", help="回答指定消息")
    answer.add_argument("--task", required=True)
    answer.add_argument("--msg-id", required=True)
    answer.add_argument("--from", dest="from_role", required=True)
    answer.add_argument("--body", required=True)
    answer.add_argument("--ref", action="append", default=[])
    answer.add_argument("--new-id", default="")
    verify_msg = msg_sub.add_parser("verify", help="读回某条消息自己的送达回执")
    verify_msg.add_argument("--task", required=True)
    verify_msg.add_argument("--msg-id", required=True)

    status = sub.add_parser("status", help="打印任务状态")
    status.add_argument("--task", default="")

    snapshot = sub.add_parser("snapshot", help="打印设计契约只读快照")
    snapshot.add_argument("--task", default="")

    board = sub.add_parser("board", help="打印看板数据（不启动服务）")
    board.add_argument("--task", default="")

    serve_cmd = sub.add_parser("board-serve", help="启动只读看板 HTTP 服务")
    serve_cmd.add_argument("--host", default="127.0.0.1")
    serve_cmd.add_argument("--port", type=int, default=8765)
    serve_cmd.add_argument("--token", default=os.environ.get("TRISESSION_BOARD_TOKEN", ""))
    serve_cmd.add_argument("--allow-remote", action="store_true")
    serve_cmd.add_argument("--insecure-loopback", action="store_true")

    init_parser = sub.add_parser("board-init", help="显式初始化看板 token（不建状态库）")
    init_parser.add_argument("--token", default="")

    sub.add_parser("rebuild", help="按事件日志重建投影")

    window = sub.add_parser("window", help="打开独立 Windows 只读进度窗")
    window.add_argument("--board-url", default="http://127.0.0.1:8765")
    window.add_argument("--task", default="")
    window.add_argument("--refresh", type=int, default=8)
    window.add_argument("--width", type=int, default=1120)
    window.add_argument("--height", type=int, default=800)
    window.add_argument("--demo", action="store_true", help="合成 Demo 入口（页面明确标注）")
    window.add_argument("--no-launch", action="store_true")
    window_check = sub.add_parser("window-check", help="校验冻结设计资产哈希")
    window_check.add_argument("--json", action="store_true")

    sim = sub.add_parser("sim", help="合成宿主注入（仅 synthetic 适配器）")
    sim_sub = sim.add_subparsers(dest="sim_command", required=True)
    sim_status = sim_sub.add_parser("status")
    sim_status.add_argument("--role", required=True)
    sim_set = sim_sub.add_parser("set")
    sim_set.add_argument("--role", required=True)
    sim_set.add_argument("--status", required=True, choices=("idle", "busy", "offline"))
    sim_unknown = sim_sub.add_parser("unknown")
    sim_unknown.add_argument("--role", required=True)
    sim_expect = sim_sub.add_parser("expect")
    sim_expect.add_argument("--role", required=True)
    sim_expect.add_argument("--host", default="")
    sim_expect.add_argument("--session-id", default="")
    sim_stopped = sim_sub.add_parser("stopped")
    sim_stopped.add_argument("--role", required=True)
    sim_stopped.add_argument("--task", required=True)
    sim_stopped.add_argument("--attempt", type=int, required=True)

    ctrl = sub.add_parser("controller", help="查看或切换唯一主控端角色")
    ctrl_sub = ctrl.add_subparsers(dest="ctrl_command", required=True)
    ctrl_sub.add_parser("show", help="显示当前主控端")
    ctrl_sw = ctrl_sub.add_parser("switch", help="移交主控权（无活动主任务时允许）")
    ctrl_sw.add_argument("--to", required=True, help="新主控端名称，如 antigravity / codex")

    ps = sub.add_parser("plan-suggest", help="按分工模板、任务难度与剩余 token 额度推荐派工计划")
    ps.add_argument("--template", default="", help="模板名（留空列出所有内置模板）")
    ps.add_argument("--difficulty", default="medium", choices=("low", "medium", "high"))
    ps.add_argument("--estimated-context", type=int, default=0, help="估算上下文 token 数（超某端上限时自动避开）")
    ps.add_argument("--quotas", default="", help="逗号分隔的 k=v 剩余额度，如 opencode=0.9,zcode=0.05")
    ps.add_argument("--quotas-json", default="{}", help="各端剩余额度 JSON（0~1 比例或 token 数）")
    ps.add_argument("--available", default="", help="逗号分隔的可用端列表（默认全部七端）")

    qm = sub.add_parser("quotas", help="查看或更新本地各端剩余额度（quotas.json）")
    qm_sub = qm.add_subparsers(dest="quotas_command", required=True)
    qm_sub.add_parser("show", help="显示当前已记录的各端剩余额度")
    qm_set = qm_sub.add_parser("set", help="更新各端剩余额度（支持合并写入）")
    qm_set.add_argument("--values", required=True, help="逗号分隔的 k=v，如 codex=0.10,antigravity=0.85,zcode=0")
    qm_sync = qm_sub.add_parser("sync-ccswitch", help="只读同步 cc-switch.db 的 4 类监控额度（Codex/DSH/Kimi/Antigravity）")
    qm_sync.add_argument("--db", default="", help="cc-switch.db 路径（默认 ~/.cc-switch/cc-switch.db）")
    qm_sync.add_argument("--since", default="", help="统计起始日期 YYYY-MM-DD（默认当月 1 日）")
    qm_sync.add_argument("--budgets", default="", help="可选覆盖预算 USD，如 codex=100,dsh=100,kimi=14,antigravity=20")

    ar = sub.add_parser("acceptor-root", help="管理独立 Codex 终验信任根（受 Windows 管理身份与部署配置约束）")
    ar_sub = ar.add_subparsers(dest="ar_command", required=True)
    ar_sub.add_parser("status", help="查看当前独立终验信任根状态（仅脱敏元信息）")
    ar_enroll = ar_sub.add_parser("enroll", help="授权 Windows 管理员显式首次登记独立 Codex 终验信任根")
    ar_enroll.add_argument("--token-sha256", required=True, help="新终验验证材料的 64 位 SHA-256 指纹")
    ar_enroll.add_argument("--issuer-id", required=True, help="受控部署认可的签发者 ID")
    ar_enroll.add_argument("--deployment-id", default="", help="目标部署 ID")
    ar_enroll.add_argument("--ledger-id", default="", help="目标账本实例 ID")
    ar_enroll.add_argument("--request-id", default="", help="幂等请求 ID")
    ar_enroll.add_argument("--valid-until", default="", help="有效期 ISO-8601 时间戳")
    ar_rot = ar_sub.add_parser("rotate", help="授权 Windows 管理员轮换当前活跃终验信任根")
    ar_rot.add_argument("--token-sha256", required=True, help="新终验验证材料的 64 位 SHA-256 指纹")
    ar_rot.add_argument("--issuer-id", required=True, help="受控部署认可的签发者 ID")
    ar_rot.add_argument("--deployment-id", default="", help="目标部署 ID")
    ar_rot.add_argument("--ledger-id", default="", help="目标账本实例 ID")
    ar_rot.add_argument("--valid-until", default="", help="有效期 ISO-8601 时间戳")
    ar_rec = ar_sub.add_parser("recover", help="授权 Windows 管理员显式恢复已撤销/过期终验信任根（推进新代次）")
    ar_rec.add_argument("--token-sha256", required=True, help="新终验验证材料的 64 位 SHA-256 指纹")
    ar_rec.add_argument("--issuer-id", required=True, help="受控部署认可的签发者 ID")
    ar_rec.add_argument("--reason", required=True, help="显式恢复原因（写入独立审计回执）")
    ar_rec.add_argument("--deployment-id", default="", help="目标部署 ID")
    ar_rec.add_argument("--ledger-id", default="", help="目标账本实例 ID")
    ar_rec.add_argument("--valid-until", default="", help="有效期 ISO-8601 时间戳")
    ar_set = ar_sub.add_parser("set", help="初始化或轮换独立 Codex 终验信任根（兼容入口）")
    ar_set.add_argument("--token", default="", help="新的终验凭证（或通过 --token-sha256 指定摘要）")
    ar_set.add_argument("--token-sha256", default="", help="新的终验凭证 SHA-256 摘要")
    ar_set.add_argument("--issuer-id", default="", help="签发者 ID")
    ar_set.add_argument("--request-id", default="", help="幂等请求 ID")
    ar_set.add_argument("--valid-until", default="", help="有效期 ISO-8601 时间戳")
    ar_set.add_argument("--admin-token", default="", help="合成夹具轮换时需提供的当前有效终验凭证")
    ar_rev = ar_sub.add_parser("revoke", help="撤销当前独立 Codex 终验信任根")
    ar_rev.add_argument("--admin-token", default="", help="合成夹具撤销时需提供的当前有效终验凭证")
    ar_rev.add_argument("--reason", default="revoked", help="撤销原因")

    pipe_srv = sub.add_parser("admin-pipe-serve", help="启动 Windows 受保护本地命名管道管理入口（仅本机提权管理员）")
    pipe_srv.add_argument("--pipe-name", required=True, help="Windows 本地命名管道路径，如 \\\\.\\pipe\\teamup-admin-...")

    coord_srv = sub.add_parser("coordinator-serve", help="启动真实模式唯一协调器写入守护进程（校验部署配置与 service_sid）")
    coord_srv.add_argument("--pipe-name", required=True, help="唯一协调器本地命名管道路径，如 \\\\.\\pipe\\teamup-coord-...")
    coord_srv.add_argument("--allow-client-sid", action="append", default=[],
                           help="允许连接协调器管道的受限客户端 SID（仅授 0x0012018B，不含创建实例权）")
    return parser


_READONLY_NO_DB_COMMANDS = frozenset({
    "board-serve", "window", "window-check", "plan-suggest",
})
_READONLY_DB_COMMANDS = frozenset({"status", "snapshot", "board", "collect"})
_DAEMON_SERVER_COMMANDS = frozenset({"admin-pipe-serve", "coordinator-serve"})


def _parse_inline_grant_json(raw: str) -> dict[str, Any]:
    try:
        val = json.loads(raw)
    except ValueError as exc:
        raise DomainError("bad_json", f"不是合法的授权 JSON：{exc}", exit_code=EXIT_USAGE)
    if not isinstance(val, dict):
        raise DomainError("bad_json", "授权 JSON 顶层必须是对象", exit_code=EXIT_USAGE)
    return val


def _is_readonly_no_db(args: argparse.Namespace) -> bool:
    if args.command in _READONLY_NO_DB_COMMANDS:
        return True
    if args.command == "quotas" and getattr(args, "quotas_command", "") == "show":
        return True
    # synthetic 模式下兼容保留 board-init / quotas set 写入本地隔离测试配置
    if args.source != "real" and args.command in ("board-init", "quotas"):
        return True
    return False


def _is_readonly_db(args: argparse.Namespace) -> bool:
    if args.command in _READONLY_DB_COMMANDS:
        return True
    if args.command == "controller" and getattr(args, "ctrl_command", "") == "show":
        return True
    if args.command == "acceptor-root" and getattr(args, "ar_command", "") == "status":
        return True
    return False


class App:
    def __init__(self, args: argparse.Namespace, *, _locked_shared_deployment: dict | None = None):
        self.args = args
        if args.command == "accept-intent" and args.source != "real":
            raise DomainError("acceptor_pipe_required", "终验待签陈述只通过真实受保护协调器提供", exit_code=EXIT_BLOCKED)
        self.root = Path(args.state_dir) if args.state_dir else default_root()
        self.config = Path(args.config_dir) if args.config_dir else default_config()
        self.registry = build_registry(self.root / args.source, self.config, mode=args.mode)
        self._coordinator_pipe = str(getattr(args, "coordinator_pipe", "") or "").strip()
        self._cli_grant: dict[str, Any] | None = None
        gfile = str(getattr(args, "grant_file", "") or "").strip()
        if gfile:
            self._cli_grant = read_json(gfile)
        # 只读服务/窗口命令不得建目录或建库：缺库必须由看板返回 503。
        if _is_readonly_no_db(args):
            self.service = None  # type: ignore[assignment]
            return
        # 真实模式单写入边界：普通 CLI 绝不直接创建目录或打开可写 real/hub.sqlite3
        if args.source == "real":
            if args.mode == "synthetic":
                raise DomainError(
                    "real_requires_native",
                    "真实来源必须使用 native 适配器；禁止 real + synthetic 混合模式",
                    exit_code=EXIT_USAGE,
                )
            if _is_readonly_db(args) and args.command != "status":
                self.service = Service(
                    self.root, self.registry, create=False, source="real", read_only=True,
                    control_role=getattr(args, "control_role", ""),
                )
                return
            if args.command in _DAEMON_SERVER_COMMANDS:
                from .admin_auth import load_deployment_config

                dep, dep_err = load_deployment_config(self.config / "deployment.json")
                if dep is None:
                    raise DomainError(
                        "deployment_config_missing",
                        f"真实模式启动受保护协调器服务失败：缺少可验证部署配置（{dep_err}）",
                        exit_code=EXIT_BLOCKED,
                    )
                if str(dep.get("deployment_id") or "").startswith(("DEP-SIX-TEST-", "DEP-SIX-PROD-")):
                    if args.command != "coordinator-serve":
                        raise DomainError("shared_daemon_unavailable", "共享试点只允许唯一协调器入口",
                                          exit_code=EXIT_BLOCKED)
                    if _locked_shared_deployment is None or dep != _locked_shared_deployment:
                        raise DomainError("shared_lifecycle_unlocked", "共享协调器必须持有当前部署的生命周期锁",
                                          exit_code=EXIT_BLOCKED)
                if str(dep.get("coordinator_pipe") or "").casefold() != args.pipe_name.casefold():
                    raise DomainError("coordinator_pipe_untrusted", "服务管道必须与受控部署一致", exit_code=EXIT_BLOCKED)
                if set(getattr(args, "allow_client_sid", ())) - set(dep["allowed_mcp_client_sids"]):
                    raise DomainError("coordinator_clients_untrusted", "启动参数不能扩大客户端白名单", exit_code=EXIT_BLOCKED)
                if args.command == "coordinator-serve" and dep.get("shared_ledger_test") is True:
                    from scripts.six_host_shared_pilot import preflight_shared_filesystem, verify_enrolled_root

                    try:
                        verify_enrolled_root(dep)
                        preflight_shared_filesystem(dep, self.config)
                    except (OSError, ValueError, TypeError, KeyError, RuntimeError, PermissionError) as exc:
                        raise DomainError("shared_preflight_unverified", "六端目标或只读账本未核实，拒绝初始化协调器",
                                          exit_code=EXIT_BLOCKED) from exc
                # 绝不在 service_sid 校验通过前建目录：目录创建延后至 Service.__init__ 验权通过后的 Store.__init__
                self.service = Service(
                    self.root, self.registry, source="real",
                    control_role=getattr(args, "control_role", ""),
                    coordinator_service=True,
                )
                return
            from .admin_auth import load_coordinator_client

            self._client_descriptor = load_coordinator_client(self.config, self._coordinator_pipe)
            if self._client_descriptor is None:
                code = "coordinator_client_unverified" if self._coordinator_pipe else "real_single_writer_required"
                raise DomainError(
                    code, "缺少可信协调器连接描述或管道不匹配，拒绝向真实端发送请求", exit_code=EXIT_BLOCKED,
                )
            self._coordinator_pipe = self._client_descriptor["coordinator_pipe"]
            self.service = None  # type: ignore[assignment]
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self.service = Service(self.root, self.registry, source=args.source,
                               control_role=getattr(args, "control_role", ""))
        if self._cli_grant is not None:
            self.service.set_operation_grant(self._cli_grant)

    def _forward_via_coordinator_pipe(self) -> tuple[dict[str, Any], int]:
        from .admin_auth import call_admin_pipe

        args = self.args
        req: dict[str, Any] = {}
        if args.command == "status":
            req = {"op": "status", "args": {"task_id": args.task}}
        elif args.command == "accept-intent":
            req = {"op": "accept_intent", "args": {"task_id": args.task}}
        elif args.command == "acceptor-root" and args.ar_command in ("enroll", "rotate", "revoke", "recover"):
            req = {
                "op": args.ar_command,
                "token_sha256": getattr(args, "token_sha256", ""),
                "issuer_id": getattr(args, "issuer_id", ""),
                "deployment_id": getattr(args, "deployment_id", ""),
                "ledger_instance_id": getattr(args, "ledger_id", ""),
                "request_id": getattr(args, "request_id", ""),
                "valid_until": getattr(args, "valid_until", ""),
                "reason": getattr(args, "reason", ""),
            }
        elif args.command == "bind":
            req = {
                "op": "bind",
                "grant": self._cli_grant,
                "args": {
                    "role": args.role, "host": args.host, "session_id": args.session_id,
                    "title": args.title, "evidence": read_json(args.evidence) if args.evidence else {},
                    "verified": args.verified, "affected": args.affected,
                    "blocked_reason": args.blocked_reason, "account": args.account,
                    "workspace": args.workspace, "host_version": args.host_version,
                    "transport": args.transport, "evidence_path": args.evidence_path,
                    "capabilities": args.capability, "manifest_hash": args.manifest_hash,
                    "harness": args.harness, "actor": args.actor,
                },
            }
        elif args.command == "revoke-binding":
            req = {
                "op": "revoke_binding",
                "grant": self._cli_grant,
                "args": {"role": args.role, "reason": getattr(args, "reason", "revoked"), "actor": args.actor},
            }
        elif args.command == "accept":
            acc_grant = self._cli_grant
            if getattr(args, "accept_grant_file", ""):
                acc_grant = read_json(args.accept_grant_file)
            elif getattr(args, "accept_grant_json", ""):
                acc_grant = _parse_inline_grant_json(args.accept_grant_json)
            req = {
                "op": "accept_task",
                "grant": acc_grant,
                "args": {
                    "task_id": args.task, "note": args.note, "actor": args.actor,
                    "acceptor_token": getattr(args, "acceptor_token", ""),
                    "acceptor_grant": acc_grant,
                },
            }
        elif args.command == "task" and args.task_command == "create":
            candidate: dict[str, Any] = {}
            if args.candidate:
                candidate = read_json(args.candidate)
            elif args.commit or args.exe_sha256 or args.asar_sha256:
                candidate = {"commit": args.commit, "exe_sha256": args.exe_sha256,
                             "asar_sha256": args.asar_sha256}
            plan = read_plan(args.plan) if args.plan else None
            req = {
                "op": "create_task",
                "grant": self._cli_grant,
                "args": {
                    "title": args.title, "scope": args.scope,
                    "candidate": candidate or None, "plan": plan,
                    "actor": args.actor, "allow_multiple": args.allow_multiple,
                    "require_plan_confirm": bool(getattr(args, "require_plan_confirm", False)),
                },
            }
        elif args.command == "task" and args.task_command == "confirm-plan":
            req = {
                "op": "confirm_plan",
                "grant": self._cli_grant,
                "args": {
                    "task_id": args.task, "actor": args.actor,
                    "expected_version": getattr(args, "version", None),
                    "expected_digest": getattr(args, "digest", ""),
                },
            }
        elif args.command == "task" and args.task_command == "scope":
            req = {
                "op": "update_scope",
                "grant": self._cli_grant,
                "args": {"task_id": args.task, "scope": args.scope, "actor": args.actor},
            }
        elif args.command == "task" and args.task_command == "candidate":
            cand = read_json(args.candidate)
            obs = candidate_from_dir(args.candidate_dir, args.commit) if args.candidate_dir else None
            req = {
                "op": "update_candidate",
                "grant": self._cli_grant,
                "args": {"task_id": args.task, "candidate": cand, "observed": obs, "actor": args.actor},
            }
        elif args.command == "task" and args.task_command == "cancel":
            req = {
                "op": "cancel_request",
                "grant": self._cli_grant,
                "args": {"task_id": args.task, "reason": args.reason, "actor": args.actor},
            }
        elif args.command == "task" and args.task_command == "cancel-stop":
            req = {
                "op": "cancel_stop",
                "grant": self._cli_grant,
                "args": {
                    "task_id": args.task, "role": args.role, "attempt_no": args.attempt or None,
                    "evidence": args.evidence, "children_stopped": args.children_stopped,
                    "children_evidence": args.children_evidence, "actor": args.actor,
                },
            }
        elif args.command == "task" and args.task_command == "cancel-confirm":
            req = {
                "op": "cancel_confirm",
                "grant": self._cli_grant,
                "args": {"task_id": args.task, "reason": args.reason, "actor": args.actor},
            }
        elif args.command == "dispatch":
            observed = candidate_from_dir(args.candidate_dir, args.commit) if args.candidate_dir else None
            roles = [r.strip() for r in str(getattr(args, "roles", "") or "").split(",") if r.strip()]
            req = {
                "op": "dispatch",
                "grant": self._cli_grant,
                "args": {
                    "task_id": args.task, "roles": roles or None,
                    "observed_candidate": observed, "actor": args.actor,
                },
            }
            if args.isolated_retry_json:
                req["args"]["isolated_retry"] = json.loads(Path(args.isolated_retry_json).read_text(encoding="utf-8"))
        elif args.command == "timeout":
            req = {
                "op": "timeout",
                "grant": self._cli_grant,
                "args": {
                    "task_id": args.task, "role": args.role,
                    "attempt_no": args.attempt or None, "note": args.note, "actor": args.actor,
                },
            }
        elif args.command == "stop-confirm":
            req = {
                "op": "stop_confirm",
                "grant": self._cli_grant,
                "args": {
                    "task_id": args.task, "role": args.role,
                    "attempt_no": args.attempt or None, "evidence": args.evidence,
                    "children_stopped": args.children_stopped,
                    "children_evidence": args.children_evidence, "actor": args.actor,
                },
            }
        elif args.command == "poll":
            req = {"op": "poll", "grant": self._cli_grant, "args": {"task_id": args.task or None}}
        elif args.command == "verify-delivery":
            req = {
                "op": "verify_delivery",
                "grant": self._cli_grant,
                "args": {"task_id": args.task, "role": args.role, "actor": args.actor},
            }
        elif args.command == "handback":
            req = {
                "op": "handback",
                "grant": self._cli_grant,
                "args": {"task_id": args.task, "role": args.role, "attempt_no": args.attempt},
            }
        elif args.command == "msg" and args.msg_command == "send":
            req = {
                "op": "send_message",
                "grant": self._cli_grant,
                "args": {
                    "task_id": args.task, "from_role": args.from_role, "to_role": args.to_role,
                    "kind": args.kind, "body": args.body, "refs": args.ref, "msg_id": args.msg_id,
                },
            }
        elif args.command == "msg" and args.msg_command == "answer":
            req = {
                "op": "answer_message",
                "grant": self._cli_grant,
                "args": {
                    "task_id": args.task, "msg_id": args.msg_id, "from_role": args.from_role,
                    "body": args.body, "refs": args.ref, "msg_id_new": args.new_id,
                    "actor": args.actor or args.from_role,
                },
            }
        elif args.command == "msg" and args.msg_command == "verify":
            req = {
                "op": "verify_message",
                "grant": self._cli_grant,
                "args": {"task_id": args.task, "msg_id": args.msg_id, "actor": args.actor},
            }
        elif args.command == "review":
            req = {
                "op": "review",
                "grant": self._cli_grant,
                "args": {
                    "task_id": args.task, "role": args.role, "decision": args.decision,
                    "note": args.note, "attempt_no": args.attempt,
                    "handback_id": args.handback_id, "receipt_id": args.receipt_id,
                    "actor": args.actor,
                },
            }
        elif args.command == "controller" and args.ctrl_command == "switch":
            req = {
                "op": "switch_controller",
                "grant": self._cli_grant,
                "args": {"new_role": args.to, "actor": args.actor},
            }
        else:
            raise DomainError(
                "real_single_writer_required",
                f"命令 {args.command} 在真实模式下必须由受保护协调器唯一写入进程执行",
                exit_code=EXIT_BLOCKED,
            )
        dep_cli = self._client_descriptor
        resp = call_admin_pipe(
            self._coordinator_pipe,
            req,
            timeout_sec=float((dep_cli or {}).get("pipe_io_timeout_sec") or 10.0),
            expected_server_sid=str((dep_cli or {}).get("service_sid") or "").strip(),
            expected_server_mode=str((dep_cli or {}).get("service_sid_mode") or "token_user").strip().lower(),
            require_server_identity=(self.args.source == "real"),
        )
        return resp, 0 if resp.get("ok") else EXIT_BLOCKED

    def run(self) -> tuple[dict[str, Any], int]:
        if self.args.source == "real" and self.args.mode == "synthetic":
            raise DomainError("real_requires_native",
                              "真实来源必须使用 native 适配器；禁止 real + synthetic 混合模式",
                              exit_code=EXIT_USAGE)
        if self.args.source == "real" and self.service is None and not _is_readonly_no_db(self.args):
            return self._forward_via_coordinator_pipe()
        handler = getattr(self, f"cmd_{self.args.command.replace('-', '_')}", None)
        if handler is None:
            raise DomainError("unknown_command", f"未知命令：{self.args.command}", exit_code=EXIT_USAGE)
        if _is_readonly_no_db(self.args) or _is_readonly_db(self.args) or self.args.command in _DAEMON_SERVER_COMMANDS:
            return handler()  # 只读/常驻守护命令不持有全局写锁
        with self.service.store.lock():
            return handler()

    def cmd_init(self) -> tuple[dict[str, Any], int]:
        return {"ok": True, "state_dir": str(self.root), "source": self.args.source,
                "config_dir": str(self.config), "mode": self.args.mode,
                "roles": list(ROLES)}, 0

    def cmd_bind(self) -> tuple[dict[str, Any], int]:
        evidence = read_json(self.args.evidence) if self.args.evidence else {}
        result = self.service.bind(role=self.args.role, host=self.args.host,
                                   session_id=self.args.session_id, title=self.args.title,
                                   evidence=evidence, verified=self.args.verified,
                                   affected=self.args.affected,
                                   blocked_reason=self.args.blocked_reason,
                                   account=self.args.account, workspace=self.args.workspace,
                                   host_version=self.args.host_version,
                                   transport=self.args.transport,
                                   evidence_path=self.args.evidence_path,
                                   capabilities=self.args.capability,
                                   manifest_hash=self.args.manifest_hash, harness=self.args.harness,
                                   actor=self.args.actor)
        return result, 0 if result["ok"] else EXIT_BLOCKED

    def cmd_revoke_binding(self) -> tuple[dict[str, Any], int]:
        return self.service.revoke_binding(role=self.args.role, reason=self.args.reason,
                                           actor=self.args.actor), 0

    def cmd_task(self) -> tuple[dict[str, Any], int]:
        args = self.args
        if args.task_command == "create":
            candidate: dict[str, Any] = {}
            if args.candidate:
                candidate = read_json(args.candidate)
            elif args.commit or args.exe_sha256 or args.asar_sha256:
                candidate = {"commit": args.commit, "exe_sha256": args.exe_sha256,
                             "asar_sha256": args.asar_sha256}
            plan = read_plan(args.plan) if args.plan else None
            return self.service.create_task(title=args.title, scope=args.scope,
                                           candidate=candidate, plan=plan, actor=args.actor,
                                           allow_multiple=args.allow_multiple,
                                           require_plan_confirm=bool(getattr(args, "require_plan_confirm", False))), 0
        if args.task_command == "confirm-plan":
            return self.service.confirm_plan(
                task_id=args.task,
                actor=args.actor,
                expected_version=getattr(args, "version", None),
                expected_digest=getattr(args, "digest", ""),
            ), 0
        if args.task_command == "scope":
            return self.service.update_scope(task_id=args.task, scope=args.scope,
                                             actor=args.actor), 0
        if args.task_command == "candidate":
            candidate = read_json(args.candidate)
            observed = candidate_from_dir(args.candidate_dir, args.commit) if args.candidate_dir else None
            return self.service.update_candidate(task_id=args.task, candidate=candidate,
                                                 observed=observed, actor=args.actor), 0
        if args.task_command == "cancel":
            return self.service.cancel_request(task_id=args.task, reason=args.reason,
                                               actor=args.actor), 0
        if args.task_command == "cancel-stop":
            return self.service.cancel_stop(task_id=args.task, role=args.role,
                                            attempt_no=args.attempt or None,
                                            evidence=args.evidence,
                                            children_stopped=args.children_stopped,
                                            children_evidence=args.children_evidence,
                                            actor=args.actor), 0
        return self.service.cancel_confirm(task_id=args.task, reason=args.reason,
                                           actor=args.actor), 0

    def cmd_dispatch(self) -> tuple[dict[str, Any], int]:
        observed = None
        if self.args.candidate_dir:
            observed = candidate_from_dir(self.args.candidate_dir, self.args.commit)
        roles = [role.strip() for role in self.args.roles.split(",") if role.strip()]
        result = self.service.dispatch(task_id=self.args.task, roles=roles or None,
                                       observed_candidate=observed, actor=self.args.actor,
                                       isolated_retry=(json.loads(Path(self.args.isolated_retry_json).read_text(encoding="utf-8"))
                                                       if self.args.isolated_retry_json else None))
        return result, 0 if result["ok"] else EXIT_BLOCKED

    def cmd_poll(self) -> tuple[dict[str, Any], int]:
        return self.service.poll(self.args.task or None), 0

    def cmd_verify_delivery(self) -> tuple[dict[str, Any], int]:
        return self.service.verify_delivery(task_id=self.args.task, role=self.args.role,
                                            actor=self.args.actor), 0

    def cmd_timeout(self) -> tuple[dict[str, Any], int]:
        return self.service.timeout(task_id=self.args.task, role=self.args.role,
                                    attempt_no=self.args.attempt or None, note=self.args.note,
                                    actor=self.args.actor), 0

    def cmd_stop_confirm(self) -> tuple[dict[str, Any], int]:
        return self.service.stop_confirm(task_id=self.args.task, role=self.args.role,
                                         attempt_no=self.args.attempt or None,
                                         evidence=self.args.evidence,
                                         children_stopped=self.args.children_stopped,
                                         children_evidence=self.args.children_evidence,
                                         actor=self.args.actor), 0

    def cmd_handback(self) -> tuple[dict[str, Any], int]:
        args = self.args
        observed: dict[str, str] | None = None
        if args.observed:
            observed = read_json(args.observed)
        elif args.candidate_dir:
            observed = candidate_from_dir(args.candidate_dir, args.commit)
        result = self.service.handback(
            task_id=args.task, role=args.role, attempt_no=args.attempt,
            handback_state=args.state, summary=args.summary, refs=args.ref,
            observed_candidate=observed,
            assertions=read_list(args.assertions), evidence=read_list(args.evidence),
            artifacts=read_list(args.artifacts), run_no=args.run_no,
            message_refs=args.message_refs,
            receipt_id=args.receipt_id, actor=args.role)
        return result, 0 if result.get("ok", True) else EXIT_BLOCKED

    def cmd_review(self) -> tuple[dict[str, Any], int]:
        result = self.service.review(task_id=self.args.task, role=self.args.role,
                                     decision=self.args.decision, note=self.args.note,
                                     attempt_no=self.args.attempt,
                                     handback_id=self.args.handback_id,
                                     receipt_id=self.args.receipt_id, actor=self.args.actor)
        return result, 0 if result.get("ok", True) else EXIT_BLOCKED

    def cmd_accept(self) -> tuple[dict[str, Any], int]:
        acc_grant = self._cli_grant
        if getattr(self.args, "accept_grant_file", ""):
            acc_grant = read_json(self.args.accept_grant_file)
        elif getattr(self.args, "accept_grant_json", ""):
            acc_grant = _parse_inline_grant_json(self.args.accept_grant_json)
        return self.service.accept_task(
            task_id=self.args.task,
            note=self.args.note,
            actor=self.args.actor,
            acceptor_token=getattr(self.args, "acceptor_token", ""),
            acceptor_grant=acc_grant,
        ), 0

    def cmd_collect(self) -> tuple[dict[str, Any], int]:
        return self.service.collect(self.args.task), 0

    def cmd_msg(self) -> tuple[dict[str, Any], int]:
        args = self.args
        if args.msg_command == "send":
            result = self.service.send_message(task_id=args.task, from_role=args.from_role,
                                               to_role=args.to_role, kind=args.kind, body=args.body,
                                               refs=args.ref, msg_id=args.msg_id, actor=args.from_role)
        elif args.msg_command == "answer":
            result = self.service.answer_message(task_id=args.task, msg_id=args.msg_id,
                                                 from_role=args.from_role, body=args.body,
                                                 refs=args.ref, msg_id_new=args.new_id,
                                                 actor=args.from_role)
        else:
            result = self.service.verify_message(task_id=args.task, msg_id=args.msg_id,
                                                 actor=args.actor)
        return result, 0 if result.get("ok") else EXIT_BLOCKED

    def cmd_status(self) -> tuple[dict[str, Any], int]:
        return self.service.status(self.args.task or None), 0

    def cmd_snapshot(self) -> tuple[dict[str, Any], int]:
        from .snapshot import build_snapshot

        return {"ok": True, "snapshot": build_snapshot(self.service, self.args.task or None)}, 0

    def cmd_board(self) -> tuple[dict[str, Any], int]:
        from .snapshot import build_snapshot

        return {"ok": True, "board": build_snapshot(self.service, self.args.task or None)}, 0

    def cmd_board_init(self) -> tuple[dict[str, Any], int]:
        from .board import init_token

        return init_token(self.root, self.config, token=self.args.token), 0

    def cmd_board_serve(self) -> tuple[dict[str, Any], int]:
        serve(self.root, self.config, host=self.args.host, port=self.args.port,
              token=self.args.token, mode=self.args.mode, source=self.args.source,
              allow_remote=self.args.allow_remote,
              insecure_loopback=self.args.insecure_loopback)
        return {"ok": True}, 0

    def cmd_rebuild(self) -> tuple[dict[str, Any], int]:
        return self.service.rebuild(), 0

    @staticmethod
    def _window_module():
        import importlib.util

        path = Path(__file__).resolve().parents[2] / "window" / "board_window.py"
        spec = importlib.util.spec_from_file_location("trisession_window", path)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module

    def cmd_window(self) -> tuple[dict[str, Any], int]:
        module = self._window_module()
        token = os.environ.get("TRISESSION_BOARD_TOKEN", "")
        code = module.run(board_url=self.args.board_url, token=token, task=self.args.task,
                          refresh=self.args.refresh, width=self.args.width,
                          height=self.args.height, demo=self.args.demo,
                          no_launch=self.args.no_launch)
        return {"ok": code == 0}, code

    def cmd_window_check(self) -> tuple[dict[str, Any], int]:
        module = self._window_module()
        problems = module.verify_frozen()
        return {"ok": not problems, "problems": problems,
                "frozen": module.frozen_manifest()}, 0 if not problems else 3

    def cmd_sim(self) -> tuple[dict[str, Any], int]:
        args = self.args
        adapter = self.registry.synthetic(args.role)
        assert isinstance(adapter, SyntheticAdapter)
        if args.sim_command == "status":
            return {"ok": True, "role": args.role, "session": adapter.snapshot()}, 0
        if args.sim_command == "set":
            adapter.set_status(args.status)
            return {"ok": True, "role": args.role, "status": args.status}, 0
        if args.sim_command == "unknown":
            adapter.inject_unknown()
            return {"ok": True, "role": args.role, "next_delivery": "unknown"}, 0
        if args.sim_command == "expect":
            adapter.set_expectation(host=args.host, session_id=args.session_id)
            return {"ok": True, "role": args.role}, 0
        adapter.mark_stopped(args.task, args.attempt)
        return {"ok": True, "role": args.role, "stopped": f"{args.task}/a{args.attempt}"}, 0

    def cmd_controller(self) -> tuple[dict[str, Any], int]:
        if self.args.ctrl_command == "show":
            role, gen = self.service._read_live_control_state()
            return {"ok": True, "control_role": role, "control_generation": gen, "final_acceptor": "codex"}, 0
        res = self.service.set_control_role(self.args.to, actor=self.args.actor)
        return res, 0

    def cmd_acceptor_root(self) -> tuple[dict[str, Any], int]:
        if self.args.ar_command == "status":
            cur = self.service.acceptor_trust_root()
            if not cur:
                return {"ok": True, "configured": False}, 0
            return {
                "ok": True, "configured": True,
                "subject": cur["subject"],
                "token_sha256_prefix": str(cur["token_sha256"])[:12],
                "valid_until": cur["valid_until"],
                "revoked_at": cur["revoked_at"],
                "generation": cur["generation"],
                "issuer_id": cur.get("issuer_id", ""),
                "deployment_id": cur.get("deployment_id", ""),
                "ledger_instance_id": cur.get("ledger_instance_id", ""),
                "enrolled_by_sid_digest": cur.get("enrolled_by_sid_digest", ""),
                "updated_at": cur["updated_at"],
            }, 0
        if self.args.ar_command == "enroll":
            res = self.service.enroll_acceptor_trust_root(
                token_sha256=self.args.token_sha256,
                issuer_id=self.args.issuer_id,
                deployment_id=self.args.deployment_id,
                ledger_instance_id=self.args.ledger_id,
                request_id=self.args.request_id,
                valid_until=self.args.valid_until,
            )
            return res, 0
        if self.args.ar_command == "rotate":
            res = self.service.rotate_acceptor_trust_root(
                token_sha256=self.args.token_sha256,
                issuer_id=self.args.issuer_id,
                deployment_id=self.args.deployment_id,
                ledger_instance_id=self.args.ledger_id,
                valid_until=self.args.valid_until,
            )
            return res, 0
        if self.args.ar_command == "recover":
            res = self.service.recover_acceptor_trust_root(
                token_sha256=self.args.token_sha256,
                issuer_id=self.args.issuer_id,
                reason=self.args.reason,
                deployment_id=self.args.deployment_id,
                ledger_instance_id=self.args.ledger_id,
                valid_until=self.args.valid_until,
            )
            return res, 0
        if self.args.ar_command == "set":
            res = self.service.configure_acceptor_trust_root(
                token=self.args.token,
                token_sha256=self.args.token_sha256,
                issuer_id=getattr(self.args, "issuer_id", ""),
                request_id=getattr(self.args, "request_id", ""),
                valid_until=self.args.valid_until,
                admin_token=self.args.admin_token,
            )
            return res, 0
        res = self.service.revoke_acceptor_trust_root(
            admin_token=self.args.admin_token,
            reason=self.args.reason,
        )
        return res, 0

    def cmd_admin_pipe_serve(self) -> tuple[dict[str, Any], int]:
        from .admin_auth import AdminPipeServer

        dep, dep_err = self.service._load_deployment()
        allowed_sids = list((dep or {}).get("allowed_admin_sids") or [])
        owner_sid = str((dep or {}).get("service_sid") or "").strip()
        if not allowed_sids:
            raise DomainError(
                "deployment_config_missing",
                f"启动命名管道管理入口失败：缺少受控部署白名单 SID（{dep_err}）",
                exit_code=EXIT_BLOCKED,
            )
        if not owner_sid:
            raise DomainError(
                "service_sid_required",
                "启动命名管道管理入口失败：受控部署必须配置唯一 service_sid",
                exit_code=EXIT_BLOCKED,
            )
        srv = AdminPipeServer(
            self.args.pipe_name,
            self.service.handle_admin_pipe_request,
            allowed_sids=allowed_sids,
            owner_sid=owner_sid,
            require_high_integrity=True,
            io_timeout_sec=float((dep or {}).get("pipe_io_timeout_sec") or 10.0),
        )
        srv.start()
        try:
            while srv._thread and srv._thread.is_alive():
                srv._thread.join(timeout=0.5)
        except KeyboardInterrupt:
            pass
        finally:
            srv.stop()
        return {"ok": True, "pipe_name": self.args.pipe_name}, 0

    def cmd_coordinator_serve(self) -> tuple[dict[str, Any], int]:
        from .admin_auth import AdminPipeServer, get_current_windows_token_identity, grant_coordinator_identity_queries

        dep, dep_err = self.service._load_deployment()
        if dep is None:
            raise DomainError(
                "deployment_config_missing",
                f"启动真实模式唯一协调器写入服务失败：缺少受控部署配置（{dep_err}）",
                exit_code=EXIT_BLOCKED,
            )
        owner_sid = str(dep.get("service_sid") or "").strip()
        if not owner_sid:
            raise DomainError(
                "service_sid_required",
                "启动真实模式唯一协调器写入服务失败：受控部署必须配置唯一 service_sid",
                exit_code=EXIT_BLOCKED,
            )
        allowed_sids = set(dep["allowed_admin_sids"]) | set(dep["allowed_mcp_client_sids"])
        if dep.get("acceptor_client_sid"):
            actual_service = get_current_windows_token_identity()
            if not actual_service.user_sid or dep["acceptor_client_sid"] == actual_service.user_sid:
                raise DomainError("acceptor_signer_not_separate", "独立签发账号必须与协调器实际 Windows 用户隔离",
                                  exit_code=EXIT_BLOCKED)
            allowed_sids.add(dep["acceptor_client_sid"])
        if dep.get("approval_client_sid"):
            actual_service = get_current_windows_token_identity()
            if not actual_service.user_sid or dep["approval_client_sid"] == actual_service.user_sid:
                raise DomainError("approval_identity_denied", "确认用户必须与实际协调器账号隔离",
                                  exit_code=EXIT_BLOCKED)
            allowed_sids.add(dep["approval_client_sid"])
        if dep.get("verifier_client_sid"):
            from .verifier_runner import validate_distinct_verifier_sid

            actual_service = get_current_windows_token_identity()
            if not actual_service.user_sid:
                raise DomainError("verifier_identity_denied", "独立核验账号缺少受控服务端 SID 上下文",
                                  exit_code=EXIT_BLOCKED)
            verifier_sid = validate_distinct_verifier_sid(dep, actual_service.user_sid)
            if not verifier_sid:
                raise DomainError("verifier_identity_denied", "verifier_client_sid 格式无效",
                                  exit_code=EXIT_BLOCKED)
            allowed_sids.add(verifier_sid)
        allowed_sids = sorted(allowed_sids)
        if self.args.source == "real":
            try:
                # LocalSystem already controls local tokens. Keep its SID on the pipe,
                # but grant query access explicitly only to registered account SIDs.
                grant_coordinator_identity_queries([sid for sid in allowed_sids if sid != "S-1-5-18"])
            except (OSError, ValueError) as exc:
                raise DomainError(
                    "coordinator_identity_acl_unverified",
                    "无法为已登记账号提供服务进程与令牌的只读身份查询",
                    exit_code=EXIT_BLOCKED,
                ) from exc
        if self.args.source == "real" and dep.get("shared_ledger_test") is True:
            from scripts.six_host_shared_pilot import preflight_shared_ledger

            try:
                preflight_shared_ledger(self.service, dep, self.config)
                if dep.get("production_mode") is True:
                    from scripts.six_host_shared_pilot import _seal_shared_worktrees_after_stopped, verify_production_dsh_pin

                    verify_production_dsh_pin(dep, self.config)
                    if not _seal_shared_worktrees_after_stopped(dep)["writeAccessRevoked"]:
                        raise PermissionError("interrupted worktree write access has not been revoked")
            except (OSError, ValueError, TypeError, KeyError, RuntimeError, PermissionError) as exc:
                raise DomainError("shared_preflight_unverified", "六端目标或账本状态未核实，拒绝恢复工作树或打开管道",
                                  exit_code=EXIT_BLOCKED) from exc
        if any(dep.get(host + "_manual") is not None for host in ("kimiwork", "kimicode", "antigravity")):
            import sqlite3
            from .kimiwork_coordinator import initialize_manual_runtimes

            try:
                initialize_manual_runtimes(self.service, dep)
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise DomainError("kimiwork_startup_unverified", "签名身份或手动工作树恢复未核实",
                                  exit_code=EXIT_BLOCKED) from exc
        if self.args.source == "real" and dep.get("shared_ledger_test") is True:
            from scripts.six_host_shared_pilot import seed_or_check_shared_ledger

            try:
                seed_or_check_shared_ledger(self.service, dep, self.config)
                if dep.get("production_mode") is True:
                    from scripts.six_host_shared_pilot import initialize_production_connections

                    from .headless_coordinator import initialize as initialize_headless_runner

                    initialize_production_connections(self.service, dep, self.config)
                    initialize_headless_runner(self.service, dep, self.config)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError, PermissionError) as exc:
                raise DomainError("shared_seed_unverified", "六端静态初始化未核实或存在部分状态，保留现场并拒绝打开管道",
                                  exit_code=EXIT_BLOCKED) from exc
        srv = AdminPipeServer(
            self.args.pipe_name,
            self.service.handle_coordinator_pipe_request,
            allowed_sids=allowed_sids,
            owner_sid=owner_sid,
            io_timeout_sec=float((dep or {}).get("pipe_io_timeout_sec") or 10.0),
        )
        is_six_pilot = self.args.source == "real" and str(dep.get("deployment_id") or "").startswith(
            ("DEP-SIX-TEST-", "DEP-SIX-PROD-"))
        if is_six_pilot:
            from .lifecycle import register_shutdown_check

            register_shutdown_check(dep, lambda: (getattr(srv, "_thread", None) is None
                                      or not srv._thread.is_alive())
                                     and not getattr(srv, "_initial_handle", None)
                                     and not getattr(srv, "_stop_event", None))
        phase = "shared" if dep.get("shared_ledger_test") is True else "bootstrap"
        stop = self.config / (phase + ".stop") if is_six_pilot else None
        service_control = getattr(self, "_service_control", None)
        advance_tasks = None
        if service_control is not None and dep.get("production_task_preauth") is True:
            from .shared_task_start import advance

            advance_tasks = advance
        srv.start()
        last_advance_error = None
        try:
            if service_control is not None:
                service_control[1]()
            while srv._thread and srv._thread.is_alive():
                srv._thread.join(timeout=0.5)
                if service_control is not None and service_control[0].is_set():
                    break
                if advance_tasks is not None and srv._thread.is_alive():
                    try:
                        advance_tasks(self.service, dep)
                    except (DomainError, OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
                        error_type = type(exc).__name__
                        if error_type != last_advance_error:
                            print(f"Production task advancement failed ({error_type}).", file=sys.stderr)
                        last_advance_error = error_type
                    else:
                        last_advance_error = None
                if stop is not None and stop.is_file():
                    from .admin_auth import _MODIFY_RIGHTS, _path_access_is_protected, verify_protected_path

                    if (verify_protected_path(stop, service_sid=owner_sid, private=True, exact_trust=True)
                            and _path_access_is_protected(stop, {"S-1-5-18", "S-1-5-32-544"}, _MODIFY_RIGHTS)):
                        break
        except KeyboardInterrupt:
            pass
        finally:
            srv.stop()
            if service_control is not None and dep.get("shared_ledger_test") is True:
                from scripts.six_host_shared_pilot import _seal_shared_worktrees_after_stopped

                report = _seal_shared_worktrees_after_stopped(dep)
                if not report["writeAccessRevoked"]:
                    raise DomainError("production_closeout_unverified", "常驻协调器退出后的工作树收权仍需核验",
                                      exit_code=EXIT_BLOCKED)
        return {"ok": True, "pipe_name": self.args.pipe_name}, 0

    def cmd_quotas(self) -> tuple[dict[str, Any], int]:
        from .scheduler import load_quotas, save_quotas, sync_quotas_from_ccswitch

        qpath = self.config / "quotas.json"
        if self.args.quotas_command == "show":
            return {"ok": True, "path": str(qpath), "quotas": load_quotas(qpath)}, 0
        if self.args.quotas_command == "sync-ccswitch":
            budgets: dict[str, float] = {}
            if self.args.budgets:
                for pair in self.args.budgets.split(","):
                    if "=" in pair:
                        k, v = pair.split("=", 1)
                        budgets[k.strip().lower()] = float(v.strip())
            db_path = Path(self.args.db) if self.args.db else (Path.home() / ".cc-switch" / "cc-switch.db")
            res = sync_quotas_from_ccswitch(
                db_path, qpath, since_date=self.args.since, budgets=budgets or None,
            )
            return {"ok": True, "path": str(qpath), **res}, 0
        updates: dict[str, float] = {}
        for pair in self.args.values.split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                updates[k.strip().lower()] = float(v.strip())
        saved = save_quotas(qpath, updates, merge=True)
        return {"ok": True, "path": str(qpath), "quotas": saved}, 0

    def cmd_plan_suggest(self) -> tuple[dict[str, Any], int]:
        from .scheduler import list_templates, load_quotas, schedule_plan

        if not self.args.template:
            return {"ok": True, "templates": list_templates()}, 0
        quotas: dict[str, float] = load_quotas(self.config / "quotas.json")
        if self.args.quotas_json and self.args.quotas_json != "{}":
            parsed_q = json.loads(self.args.quotas_json)
            if not isinstance(parsed_q, dict):
                raise DomainError("bad_json", "--quotas-json 顶层必须是 JSON 对象", exit_code=EXIT_USAGE)
            import math
            for k, v in parsed_q.items():
                val = float(v)
                if not math.isfinite(val):
                    raise DomainError("bad_quota", f"非法额度数值：{k}={v!r}", exit_code=EXIT_USAGE)
                quotas[str(k).strip().lower()] = val
        if self.args.quotas:
            import math
            for pair in self.args.quotas.split(","):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    val = float(v.strip())
                    if not math.isfinite(val):
                        raise DomainError("bad_quota", f"非法额度数值：{k}={v!r}", exit_code=EXIT_USAGE)
                    quotas[k.strip().lower()] = val
        avail = [x.strip() for x in self.args.available.split(",") if x.strip()] if self.args.available else None
        ctrl = self.args.control_role or "auto"
        result = schedule_plan(
            self.args.template,
            control_role=ctrl,
            difficulty=self.args.difficulty,
            quotas=quotas,
            available_agents=avail,
            estimated_context=int(getattr(self.args, "estimated_context", 0) or 0),
        )
        return {"ok": True, **result}, 0


@contextmanager
def _shared_lifecycle_for_args(args, expected_deployment=None, expected_config_sha256=""):
    if args.source == "real" and args.command == "coordinator-serve":
        from .admin_auth import load_deployment_config
        from .lifecycle import coordinator_lifecycle, authorize_coordinator_phase

        config_dir = Path(args.config_dir) if args.config_dir else default_config()
        dep, _ = load_deployment_config(config_dir / "deployment.json")
        if expected_deployment is not None and dep != expected_deployment:
            raise PermissionError("coordinator deployment differs from the requested phase")
        if dep and str(dep.get("deployment_id") or "").startswith(("DEP-SIX-TEST-", "DEP-SIX-PROD-")):
            if not isinstance(expected_deployment, dict) or dep != expected_deployment:
                raise PermissionError("shared coordinator requires the exact phase deployment")
            with coordinator_lifecycle(dep, config_dir):
                reloaded, _ = load_deployment_config(config_dir / "deployment.json")
                if reloaded != dep or reloaded != expected_deployment:
                    raise PermissionError("shared deployment changed during lifecycle acquisition")
                authorize_coordinator_phase(reloaded, config_dir,
                                            expected_phase="shared" if reloaded.get("shared_ledger_test") else "bootstrap",
                                            expected_config_sha256=expected_config_sha256)
                yield dep
            return
    yield None


def main(argv: list[str] | None = None, *, _expected_shared_deployment=None,
         _expected_shared_config_sha256="", _service_control=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with _shared_lifecycle_for_args(args, _expected_shared_deployment, _expected_shared_config_sha256) as locked_deployment:
            if _service_control is not None and not (locked_deployment or {}).get("production_mode"):
                raise PermissionError("SCM control requires the protected production deployment")
            app = App(args, _locked_shared_deployment=locked_deployment)
            app._service_control = _service_control
            payload, code = app.run()
            if args.command == "board-serve" or _service_control is not None:
                return code
            emit(payload)
            return code
    except DomainError as exc:
        if _service_control is None:
            emit(exc.as_dict())
        else:
            from .windows_service import report_service_error

            report_service_error("TeamUpCoordinator", exc.code, exc.exit_code)
        return exc.exit_code
    except FileNotFoundError as exc:
        if _service_control is None:
            emit({"ok": False, "code": "file_not_found", "error": str(exc)})
        else:
            from .windows_service import report_service_error

            report_service_error("TeamUpCoordinator", "file_not_found", EXIT_USAGE)
        return EXIT_USAGE
    except Exception as exc:
        if _service_control is None:
            emit({"ok": False, "code": "internal_error", "error": f"{type(exc).__name__}: {exc}"})
        else:
            from .windows_service import report_service_error

            report_service_error("TeamUpCoordinator", type(exc).__name__, EXIT_ERROR)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())






