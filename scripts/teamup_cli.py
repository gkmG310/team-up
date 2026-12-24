"""JSON client for the Team Up desktop user's loopback workbench."""

import argparse
from contextlib import contextmanager
import base64
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlencode
import uuid


class CliError(Exception):
    def __init__(self, code, error=None, details=None):
        self.code = code
        self.error = error or code
        self.details = details or {}


class HelpRequested(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse can quote arbitrary argv values in its diagnostic.
        raise CliError("invalid_arguments", "Use --help for the command syntax.")

    def print_help(self, file=None):
        raise HelpRequested(self.format_help())


def dispatch_help():
    roles = ["codex", "antigravity", "kimicode", "kimiwork", "dsh", "opencode", "zcode", "codebuddy", "geminiweb"]
    overrides = {"type": "object", "propertyNames": {"enum": roles}, "additionalProperties": {"type": "string"}}
    schema = {
        "type": "object", "required": ["title", "goal", "scope"], "additionalProperties": False,
        "oneOf": [
            {"required": ["participants"], "not": {"anyOf": [{"required": [key]} for key in
                                                              ("cards", "rescueByLead", "allowPartialAcceptance")]}},
            {"required": ["cards"], "not": {"required": ["participants"]}},
        ],
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 160},
            "goal": {"type": "string", "minLength": 1, "maxLength": 8000},
            "scope": {"type": "string", "minLength": 1, "maxLength": 8000},
            "participants": {"type": "array", "minItems": 1, "maxItems": len(roles), "items": {
                "type": "object", "additionalProperties": False, "required": ["role", "paths", "summary"],
                "properties": {"role": {"enum": roles},
                               "paths": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 131}},
                               "summary": {"type": "string", "minLength": 1, "maxLength": 3000}}}},
            "cards": {"type": "array", "minItems": 1, "maxItems": 16, "items": {
                "type": "object", "additionalProperties": False,
                "required": ["cardId", "title", "eligibleRoles", "paths", "summary"],
                "properties": {
                    "cardId": {"type": "string", "pattern": "^[a-z0-9][a-z0-9._-]{1,47}$"},
                    "title": {"type": "string", "minLength": 1, "maxLength": 160},
                    "eligibleRoles": {"type": "array", "minItems": 1, "maxItems": len(roles), "uniqueItems": True,
                                      "items": {"enum": roles}},
                    "paths": {"type": "array", "minItems": 1, "maxItems": 8,
                              "items": {"type": "string", "maxLength": 131}},
                    "summary": {"type": "string", "minLength": 1, "maxLength": 3000},
                    "handoffMode": {"enum": ["warm", "cold"], "default": "warm"},
                    "verifyPythonPath": {"type": "array", "maxItems": 4,
                                         "items": {"type": "string", "maxLength": 128}},
                    "dependsOn": {"type": "array", "maxItems": 8, "uniqueItems": True,
                                  "items": {"type": "string", "pattern": "^[a-z0-9][a-z0-9._-]{1,47}$"}},
                    "verifyCommands": {"type": "array", "minItems": 1},
                    "maxAttempts": {"type": "integer", "minimum": 1, "maximum": 3, "default": 3},
                    "timeoutSeconds": {"type": "integer", "minimum": 300, "maximum": 2700, "default": 1800},
                },
            }},
            "leadRole": {"enum": ["codex", "antigravity"]},
            "useProjectReadonlyMounts": {"type": "boolean", "default": True},
            "rescueByLead": {"type": "boolean", "default": True},
            "allowPartialAcceptance": {"type": "boolean", "default": True},
            "modelOverrides": overrides, "effortOverrides": overrides,
            "executionModes": {**overrides, "additionalProperties": {"enum": ["cli", "desktop"]}},
        },
    }
    example = {"title": "W1", "goal": "实现后端契约", "scope": "仅写负责目录",
               "participants": [{"role": "codex", "paths": [], "summary": "只读汇总"},
                                {"role": "dsh", "paths": ["backend/contracts/**"], "summary": "实现契约"}]}
    return (
        "--prompt / --prompt-file、goal、scope 各最多 8000 字符。--spec-file 为 UTF-8 JSON。\n"
        "participants 声明全部参与端（含 --lead），每端仅出现一次。paths 可写单文件或目录前缀，"
        "末尾 /、/** 均规范化为目录前缀，规范化后每条最多 128 字符，写域不得重叠。\n"
        "cards 与 participants 互斥。每批 1 至 16 张，eligibleRoles 按优先顺序填写，"
        "各卡写域不得重叠，每卡最多 3 轮。dependsOn 可选声明同批次前置依赖 cardId（仅控执行顺序：上游通过后下游才入队；"
        "下游仍基于 baseCommit 并保持写域独占）。--dry-run 预览，正式提交需要一次桌面起跑审批。\n"
        "modelOverrides、effortOverrides、executionModes 为可选角色映射，仅可设置相应参与端支持的值。\n"
        "JSON Schema\n" + json.dumps(schema, ensure_ascii=False, indent=2)
        + "\n最小双端示例\n" + json.dumps(example, ensure_ascii=False, indent=2)
    )


def parser():
    root = Parser(prog="teamup")
    root.add_argument("--skill", action="store_true", help="输出版本绑定 SKILL.md 原文（无需守护进程）")
    cmd = root.add_subparsers(dest="command")
    cmd.add_parser("status")
    cmd.add_parser("worker-protocol", help="离线输出 Open Worker Protocol v1.0 JSON（无需守护进程）")
    memory = cmd.add_parser("memory").add_subparsers(dest="action", required=True)
    mem_list = memory.add_parser("list")
    mem_list.add_argument("--project", required=True)
    mem_list.add_argument("--include-invalidated", action="store_true")
    mem_invalidate = memory.add_parser("invalidate")
    mem_invalidate.add_argument("--project", required=True)
    mem_invalidate.add_argument("--id", required=True)
    mem_invalidate.add_argument("--reason", default="manual")
    profile = cmd.add_parser("profile").add_subparsers(dest="action", required=True)
    legacy = profile.add_parser("import-legacy", help="预览旧工作台项目、模型和宿主模式")
    legacy.add_argument("--source", help="旧工作台的本机 DEP-SIX-PROD-*.sqlite3 文件")
    legacy.add_argument("--apply", action="store_true", help="将已核对的设置写入当前工作台")
    legacy.add_argument("--confirm-sha256", help="已核对的预览所返回的 sha256，应用时必填")
    projects = cmd.add_parser("projects").add_subparsers(dest="action", required=True)
    projects.add_parser("list")
    create = projects.add_parser("create")
    create.add_argument("--name", required=True)
    create.add_argument("--workspace", required=True)
    create.add_argument("--readonly-mount", action="append", default=[])
    mounts = projects.add_parser("mounts").add_subparsers(dest="mount_action", required=True)
    for action in ("list", "set", "clear"):
        operation = mounts.add_parser(action)
        operation.add_argument("--project", required=True)
        if action == "set":
            operation.add_argument("--mount", action="append", required=True,
                                   help="仓库相对目标路径=仓库相对源目录")
    models = cmd.add_parser("models").add_subparsers(dest="action", required=True)
    models.add_parser("list").add_argument("--role")
    edit = models.add_parser("set")
    edit.add_argument("--role", required=True)
    edit.add_argument("--model")
    edit.add_argument("--effort")
    edit.add_argument("--mode", choices=["cli", "desktop"])
    dispatch = cmd.add_parser("dispatch", formatter_class=argparse.RawDescriptionHelpFormatter,
                              epilog=dispatch_help() + "\n\n最多并发 4 条活跃任务。预览和提交会直接拦截同仓写域冲突。")
    dispatch.add_argument("--project", required=True)
    dispatch.add_argument("--lead", choices=["codex", "antigravity"], help="默认沿用运行中的主控端")
    dispatch.add_argument("--approval-mode", choices=["auto", "strict", "default", "turbo"])
    dispatch.add_argument("--idempotency-key")
    dispatch.add_argument("--dry-run", action="store_true")
    dispatch.add_argument("--wait", action="store_true", help="提交后立即 flush 输出 taskRef 并在同进程等待到达目标状态")
    dispatch.add_argument("--wait-until", choices=["approved", "collect_ready", "accepted", "terminal"], default="collect_ready")
    dispatch.add_argument("--wait-timeout", type=int, default=1800, help="配合 --wait 使用的等待秒数，1 至 3600")
    dispatch.add_argument("--notify-url", help="可选终态 Webhook/飞书通知 URL（HTTPS 或本机回环 HTTP）")
    dispatch.add_argument("--notify-bridge-alias", help="可选本机 peer_bridge 通知别名")
    source = dispatch.add_mutually_exclusive_group(required=True)
    source.add_argument("--spec-file")
    source.add_argument("--prompt")
    source.add_argument("--prompt-file")
    tasks = cmd.add_parser("task").add_subparsers(dest="action", required=True)
    ls = tasks.add_parser("list")
    ls.add_argument("--project")
    ls.add_argument("--archived", action="store_true")
    st = tasks.add_parser("status")
    st.add_argument("--task")
    st.add_argument("--compact", action="store_true", help="精简输出（省略原始 prompt、历史消息与冗长记录，适合主控高频轮询）")
    tail = tasks.add_parser("tail", help="只读查看运行中卡片的实时进度摘要与尾部输出")
    tail.add_argument("--task", required=True)
    tail.add_argument("--card", help="可选指定单张卡片 ID")
    insp = tasks.add_parser("inspect", help="只读诊断任务单卡失败原因、verifyFailure、worktree diff --stat 与日志尾部")
    insp.add_argument("--task", required=True)
    insp.add_argument("--card", help="可选指定单张卡片 ID")
    insp.add_argument("--full", action="store_true", help="查看未截断全文；默认返回首行结论与有界紧凑视图")
    for action in ("rename", "archive", "unarchive", "say", "cancel", "accept"):
        task = tasks.add_parser(action)
        task.add_argument("--task", required=True)
        if action == "rename":
            task.add_argument("--title", required=True)
        elif action == "say":
            task.add_argument("--message", required=True)
        elif action == "cancel":
            task.add_argument("--reason", default="", help="可选终止原因，最多 240 字")
            task.add_argument("--timeout", type=int, default=15, help="同步等待执行端停写收口的秒数（0-30，默认 15）")
    retry_card_p = tasks.add_parser("retry-card", help="单卡止损切池：中止指定卡当前执行端并重新入队")
    retry_card_p.add_argument("--task", required=True)
    retry_card_p.add_argument("--card", required=True, help="要止损切池的卡片 ID")
    retry_card_p.add_argument("--exclude-role", dest="exclude_role",
                              choices=("codex", "antigravity", "kimicode", "kimiwork", "dsh", "opencode", "zcode", "codebuddy", "geminiweb"),
                              help="可选将该端加入此卡排除列表")
    retry_card_p.add_argument("--reason", default="", help="可选止损原因，最多 240 字")
    retry_card_p.add_argument("--timeout", type=int, default=15, help="同步等待旧执行端停写收口的秒数（0-30，默认 15）")
    retry = tasks.add_parser("retry-failed", help="从已结束批次读取失败卡草案")
    retry.add_argument("--task", required=True)
    retry.add_argument("--out", help="将 spec 写入尚不存在的 JSON 文件")
    retry.add_argument("--dry-run", action="store_true", help="同时执行只读派工预检")
    create_pr = tasks.add_parser("create-pr", help="为任务一键创建或更新 GitHub PR")
    create_pr.add_argument("--task", required=True)
    create_pr.add_argument("--base", default="main")
    create_pr.add_argument("--head")
    create_pr.add_argument("--title")
    create_pr.add_argument("--body")
    create_pr.add_argument("--draft", action="store_true")
    create_pr.add_argument("--dry-run", action="store_true")
    wait = cmd.add_parser(
        "wait", description="只读等待任务或策略/主控审批单状态变化，适合在后台运行。命中即输出一行 JSON 并退出。",
        epilog=("在 Agent 的后台命令工具中运行，或在 PowerShell 使用："
                'Start-Job { & "$env:LOCALAPPDATA\\TeamUp\\teamup.cmd" wait '
                "--task start-0123456789abcdef0123456789abcdef --until approved --timeout 600 }；"
                "策略/主控审批单支持 --request adminreq-<32hex> --until approved。"),
    )
    wait_target = wait.add_mutually_exclusive_group(required=True)
    wait_target.add_argument("--task", help="起跑申请 start-*、看板任务 TASK-* 或管理审批单 adminreq-*")
    wait_target.add_argument("--request", dest="request_id", help="--task 的别名，支持 start-* / adminreq-* / TASK-*")
    wait.add_argument("--until", required=True, choices=["approved", "collect_ready", "accepted", "terminal"],
                      help="approved 含已批准排队，collect_ready 为可进入验收或已验收，"
                           "accepted 为已验收，terminal 含验收、取消、拒绝、过期和失效")
    wait.add_argument("--timeout", type=int, default=600, help="等待秒数，1 至 3600，默认 600")
    diff = cmd.add_parser("diff")
    diff.add_argument("--task", required=True)
    selection = diff.add_mutually_exclusive_group(required=True)
    selection.add_argument("--role")
    selection.add_argument("--card", help="查看已通过且封存的单张批次工单")
    diff.add_argument("--text", action="store_true")
    diff.add_argument("--file", help="只读查看指定的仓库相对路径")
    export = cmd.add_parser("export", description="将已验收任务的固定提交导出为增量 Git bundle（压缩后最大 2 MiB，自动剥离内部 teamup-headless-*.json 回执）。目标文件须尚不存在。",
                            epilog='输出示例：{"ok": true, "out": "D:/path/card.bundle", "sha256": "<64hex>", '
                                   '"refs": {"refs/heads/teamup/<exec>/<role>/a1": "<commit_sha>"}}（注意 refs 为对象字典而非数组）。'
                                   "总量超限可用 --role 或 --card 分端/分卡导出；在业务仓运行 git bundle verify <bundle> 后按 refs key 执行 git fetch <bundle> <ref>。")
    export.add_argument("--task", required=True, help="看板 TASK-短号或原生任务 ID")
    selection = export.add_mutually_exclusive_group()
    selection.add_argument("--role", help="仅导出指定端，省略则导出全部已验收写入端")
    selection.add_argument("--card", help="仅导出已签终验且通过的指定批次工单")
    export.add_argument("--out", required=True, help="本机 Git bundle 输出路径")
    pr = cmd.add_parser("pr", help="GitHub PR 审校去重与预检")
    pr_sub = pr.add_subparsers(dest="action", required=True)
    pr_review = pr_sub.add_parser("review", help="预检或执行 SHA 去重 PR 审校")
    pr_review.add_argument("--repo", required=True, help="GitHub 仓库 owner/name")
    pr_review.add_argument("--pr", required=True, type=int, help="PR 编号")
    pr_review.add_argument("--sha", default="", help="可选 40 位 head SHA")
    pr_review.add_argument("--dry-run", action="store_true", help="仅只读预检是否应审校，不写入账本")
    cmd.add_parser("quota").add_subparsers(dest="action", required=True).add_parser("refresh")
    pol = cmd.add_parser("policy", help="申请切换审批策略（须经桌面人工确认窗批准）").add_subparsers(dest="action", required=True)
    pol_set = pol.add_parser("set", help="提交审批策略切换申请至桌面确认窗")
    pol_set.add_argument("--policy", required=True, type=lambda s: s.strip().lower(), choices=["auto", "strict", "default", "turbo"])
    pol_set.add_argument("--reason", default="CLI 申请切换审批策略")
    pol_set.add_argument("--idempotency-key")
    ctrl = cmd.add_parser("controller", help="申请切换唯一主控端（须经桌面人工确认窗批准）").add_subparsers(dest="action", required=True)
    ctrl_set = ctrl.add_parser("set", help="提交唯一主控切换申请至桌面确认窗")
    ctrl_set.add_argument("--role", required=True, type=lambda s: s.strip().lower(), choices=["codex", "antigravity"])
    ctrl_set.add_argument("--project", default="proj-default")
    ctrl_set.add_argument("--idempotency-key")
    reload_cmd = cmd.add_parser("reload", help="优雅换版：查看状态、排空、取消排空或等待新进程就绪")
    reload_cmd.add_argument("--status", action="store_true", help="只读查看换版状态")
    reload_cmd.add_argument("--drain-only", action="store_true", help="仅排空停止认领新卡，不触发重启")
    reload_cmd.add_argument("--cancel", action="store_true", help="取消排空，恢复认领")
    reload_cmd.add_argument("--wait", action="store_true", help="等待换版完成并通过握手就绪")
    reload_cmd.add_argument("--timeout", type=int, default=1800, help="等待秒数，5 至 7200，默认 1800")
    reload_cmd.add_argument("--reason", default="", help="可选原因，最多 160 字符")
    remote_mcp = cmd.add_parser("remote-mcp", help="远程 MCP 配置与诊断（离线可用，无需守护进程）").add_subparsers(
        dest="action", required=True
    )
    remote_mcp_setup_cmd = remote_mcp.add_parser("setup", help="检查 Tailscale Funnel、Docker 与远程 MCP 网关就绪状态")
    remote_mcp_setup_cmd.add_argument("--port", type=int, default=8767, help="远程 MCP 网关本机回环端口（默认 8767）")
    remote_mcp_setup_cmd.add_argument("--public-url", default="", help="可选显式公网 HTTPS 基础地址")
    remote_mcp_setup_cmd.add_argument("--data-dir", default="", help="可选 Team Up 数据目录")
    remote_mcp_setup_cmd.add_argument("--dry-run", action="store_true", help="演练模式（仅只读探测）")
    remote_mcp_setup_cmd.add_argument("--json", action="store_true", help="输出结构化 UTF-8 JSON")
    remote_mcp_setup_cmd.add_argument("--lang", choices=["zh", "en"], default="zh", help="输出语言（默认 zh）")
    return root


def load_worker_protocol_spec():
    repo_root = Path(__file__).resolve().parents[1]
    src_root = str(repo_root / "src")
    if src_root not in sys.path:
        sys.path.insert(0, src_root)
    from teamupd.worker_protocol import export_worker_protocol_spec
    return export_worker_protocol_spec()


def read_file(path, limit, *, size_error="input_too_large"):
    try:
        with Path(path).open("rb") as file:
            raw = file.read(limit + 1)
        if len(raw) > limit:
            raise CliError(size_error)
        return raw.decode("utf-8-sig")
    except (OSError, UnicodeError):
        raise CliError("input_file_unreadable") from None


def _output_directory_identity(path, kind):
    identities = []
    for directory in path.parents:
        st = directory.lstat()
        if (not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)
                or getattr(st, "st_file_attributes", 0) & 0x400):
            raise CliError(f"invalid_{kind}_path")
        identities.append((st.st_dev, st.st_ino))
    if os.path.lexists(path):
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
            raise CliError(f"invalid_{kind}_path")
    return identities


@contextmanager
def _pin_output_ancestors(path, kind):
    if os.name != "nt":
        yield
        return

    import ctypes
    from ctypes import wintypes

    class FileTag(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handles = []
    try:
        for directory in reversed(path.parents):
            # Read attributes, share reads and writes, and deny directory replacement while publishing.
            handle = kernel.CreateFileW(str(directory), 0x80, 0x3, None, 3, 0x02200000, None)
            if not handle or handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.append(handle)
            tag = FileTag()
            if not kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(tag), ctypes.sizeof(tag)):
                raise ctypes.WinError(ctypes.get_last_error())
            if tag.tag or tag.attributes & 0x400 or not tag.attributes & 0x10:
                raise CliError(f"invalid_{kind}_path")
        yield
    finally:
        for handle in reversed(handles):
            kernel.CloseHandle(handle)


def _regular_output_identity(st, kind):
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400 or st.st_nlink != 1:
        raise CliError(f"invalid_{kind}_path")
    return st.st_dev, st.st_ino


def write_new_file(path, content, *, kind):
    if (".." in path.parts or os.name == "nt" and (
            str(path).startswith(("\\\\?\\", "\\\\.\\")) or path.is_reserved()
            or path.drive and not path.is_absolute()
            or any(":" in part or part.endswith((" ", ".")) for part in path.parts if part != path.anchor))):
        raise CliError(f"invalid_{kind}_path")
    path = path.absolute()
    try:
        with _pin_output_ancestors(path, kind):
            parent_identity = _output_directory_identity(path, kind)
            temporary = staged_identity = None
            try:
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                    temporary = Path(stream.name)
                    staged_identity = _regular_output_identity(os.fstat(stream.fileno()), kind)
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                if (_output_directory_identity(path, kind) != parent_identity
                        or _regular_output_identity(temporary.lstat(), kind) != staged_identity):
                    raise CliError(f"invalid_{kind}_path")
                if os.name == "nt":
                    os.rename(temporary, path)
                    temporary = None
                else:
                    os.link(temporary, path)
                    temporary.unlink()
                    temporary = None
            finally:
                if temporary is not None:
                    try:
                        if (_output_directory_identity(temporary, kind) == parent_identity
                                and _regular_output_identity(temporary.lstat(), kind) == staged_identity):
                            temporary.unlink(missing_ok=True)
                    except (CliError, OSError):
                        pass
    except FileExistsError:
        raise CliError(f"{kind}_output_exists") from None
    except OSError:
        raise CliError(f"{kind}_output_unwritable") from None


def json_object(raw):
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("duplicate fields")
        return data
    try:
        obj = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(obj, dict):
            raise ValueError("expected object")
        return obj
    except (ValueError, RecursionError):
        raise CliError("invalid_json_object") from None


def _cli_session_dir() -> Path | None:
    override = str(os.environ.get("TEAMUP_SESSION_DIR") or "").strip()
    if override:
        base = Path(override).expanduser()
        if base.is_absolute():
            return base
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or ""
        if not local_app:
            return None
        base = Path(local_app)
        return (base / "TeamUp") if base.is_absolute() else None
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "TeamUp"
    xdg_state = str(os.environ.get("XDG_STATE_HOME") or "").strip()
    xdg_path = Path(xdg_state).expanduser() if xdg_state else None
    base = xdg_path if (xdg_path is not None and xdg_path.is_absolute()) else (Path.home() / ".local" / "state")
    return (base / "teamup") if base.is_absolute() else None


def _default_data_root_str() -> str:
    env_root = str(os.environ.get("TEAMUP_DATA_ROOT") or "").strip()
    if env_root:
        return str(Path(env_root).expanduser())
    if os.name == "nt":
        legacy = Path(r"D:\Teamup\data")
        if legacy.exists():
            return str(legacy)
    return str(Path.home() / ".teamup" / "data")


def _is_under_tempdir(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    roots = [Path(tempfile.gettempdir())]
    if os.name != "nt":
        roots.append(Path("/tmp"))
    for root in roots:
        try:
            if resolved.is_relative_to(root.resolve()):
                return True
        except OSError:
            pass
    return False


_PREFLIGHT_BLOCKER_SAFE_MESSAGES = {
    "invalid_verify_image": "隔离验证镜像配置非法，请修正镜像名称后重试。",
    "git_verify_image_unavailable": "隔离验证镜像不可用（需包含 git），请检查镜像配置与 Docker 运行环境。",
    "isolated_verify_unavailable": "隔离验证镜像不可用或 Docker 隔离验测运行时就绪检查未通过。",
    "verify_image_unavailable": "隔离验证镜像不可用，请检查镜像配置与 Docker 运行环境。",
    "docker_verify_unavailable": "Docker 隔离验测运行时就绪检查未通过。",
    "sensitive_path_denied": "写入路径涉及敏感文件或目录，已拒绝派发。",
    "ambiguous_redaction_denied": "文件内容触发模糊脱敏拦截，无法安全提供给远程执行端。",
    "symlink_path_denied": "写入路径包含符号链接，已拒绝派发。",
    "binary_file_denied": "写入路径包含二进制文件，已拒绝派发。",
    "file_too_large": "写入路径包含超大文件，超出远程读取限制。",
    "workspace_missing": "项目工作区目录不存在，无法执行远程隔离验测。",
    "node_git_verify_unsupported": "Node 验收命令依赖 git，但默认 Node 隔离镜像不含 git。",
    "path_outside_workspace": "写入路径超出项目工作区范围，已拒绝派发。",
    "invalid_workspace_path": "写入路径格式非法，已拒绝派发。",
}


class Workbench:
    def __init__(self):
        self.port = 0
        self.token = ""
        try:
            self._reload_session()
        except CliError:
            if self._try_autostart_daemon():
                self._wait_for_session_refresh("")
            else:
                raise
        if self.port == 8766 and not self._loopback_listening(self.port):
            old_token = self.token
            if self._try_autostart_daemon():
                self._wait_for_session_refresh(old_token)

    def _wait_for_session_refresh(self, previous_token):
        deadline = time.monotonic() + 2.5
        last_err = None
        while time.monotonic() < deadline:
            try:
                self._reload_session()
                if not previous_token or self.token != previous_token:
                    return
            except CliError as exc:
                last_err = exc
            time.sleep(0.05)
        if last_err is not None and not self.token:
            raise last_err
        self._reload_session()

    @staticmethod
    def _loopback_listening(port):
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=0.25):
                return True
        except OSError:
            return False

    @staticmethod
    def _try_autostart_daemon():
        if os.environ.get("TEAMUP_NO_AUTO_START") == "1":
            return False
        sess_dir = _cli_session_dir()
        if sess_dir is None or _is_under_tempdir(sess_dir):
            return False
        data_dir = _default_data_root_str()
        if os.name == "nt":
            start_ps1 = Path(__file__).resolve().parent / "start_teamupd.ps1"
            if not start_ps1.is_file():
                return False
            try:
                res = subprocess.run(
                    [
                        "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                        "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass",
                        "-File", str(start_ps1), "-DataDir", data_dir, "-Port", "8766",
                        "-PythonExe", sys.executable,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=45,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    check=False,
                )
                return res.returncode == 0
            except (OSError, subprocess.SubprocessError):
                return False
        start_sh = Path(__file__).resolve().parent / "start_teamupd.sh"
        if not start_sh.is_file():
            return False
        try:
            res = subprocess.run(
                ["bash", str(start_sh), "--data-dir", data_dir, "--port", "8766", "--python", sys.executable],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=45,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
            return res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _reload_session(self):
        try:
            sess_dir = _cli_session_dir()
            if sess_dir is None:
                raise ValueError
            session = sess_dir / "cli-session.json"
            if not session.is_absolute():
                raise ValueError
            if os.name == "nt":
                for part in (session, *session.parents):
                    info = part.lstat()
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                        raise ValueError
            else:
                # Reject symlinks on session & sess_dir, and any non-root-owned symlinked ancestor
                # (tolerates OS-standard root symlinks like macOS /var->/private/var and /home->/var/home).
                for part in (session, sess_dir):
                    info = part.lstat()
                    if stat.S_ISLNK(info.st_mode):
                        raise ValueError
                for part in sess_dir.parents:
                    info = part.lstat()
                    if stat.S_ISLNK(info.st_mode) and getattr(info, "st_uid", 0) != 0:
                        raise ValueError
            data = json_object(read_file(session, 4096))
            port, token, pid = data.get("port"), data.get("token"), data.get("pid")
            if (data.get("schema") != "teamup.cli_session.v1" or type(port) is not int or not 1 <= port <= 65535
                    or not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token)):
                raise ValueError
        except (OSError, KeyError, ValueError, CliError):
            raise CliError("cli_session_unavailable", "Start the Team Up workbench first.") from None
        self.port = port
        self.token = token
        self.pid = pid if type(pid) is int else None
        raw_dd = data.get("dataDir")
        self.data_dir = str(raw_dd).strip() if isinstance(raw_dd, str) and raw_dd.strip() else None

    @staticmethod
    def _limit_socket(sock, deadline):
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            sock.settimeout(left)

    def _prove_connection(self, conn, deadline=None):
        conn.connect()
        identity = conn.sock
        conn.auto_open = False
        challenge = secrets.token_hex(32)
        conn.request("GET", "/api/cli/proof?challenge=" + challenge)
        self._limit_socket(identity, deadline)
        verification = conn.getresponse()
        expected = hmac.new(self.token.encode("ascii"), ("teamup.cli_session.v1:" + challenge).encode("ascii"),
                            hashlib.sha256).hexdigest()
        if verification.status != 200:
            raise CliError("cli_session_stale")
        try:
            self._limit_socket(identity, deadline)
            proof = json_object(verification.read(513).decode("utf-8")).get("proof")
        except (CliError, UnicodeError):
            raise CliError("cli_session_stale") from None
        if (conn.sock is not identity or not isinstance(proof, str)
                or not re.fullmatch(r"[0-9a-f]{64}", proof) or not hmac.compare_digest(proof, expected)):
            raise CliError("cli_session_stale")
        return identity

    def call(self, path, *, data=None, query=None, timeout=None, idempotency_key=None,
             _retried_stale=False, allow_session_refresh=True):
        method = "GET" if data is None else "POST"
        uri = path + ("?" + urlencode(query) if query else "")
        deadline = None if timeout is None else time.monotonic() + timeout
        # A protected export can spend up to 120 seconds verifying sealed worktrees.
        if timeout is None:
            timeout = (135 if path == "/api/cli/export" and method == "GET" else
                       200 if path in ("/api/cli/dispatch", "/api/projects", "/api/projects/readonly-mounts")
                       and method == "POST" else 35)
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{4,128}", idempotency_key)):
            raise CliError("invalid_idempotency_key")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        sent = False
        try:
            body = None if data is None else json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
            try:
                identity = self._prove_connection(conn, deadline)
            except (CliError, ConnectionRefusedError) as exc:
                is_stale = isinstance(exc, CliError) and exc.code == "cli_session_stale"
                if (allow_session_refresh and method == "GET"
                        and (is_stale or isinstance(exc, ConnectionRefusedError)) and not _retried_stale):
                    conn.close()
                    prev = (self.port, self.token)
                    try:
                        self._reload_session()
                    except CliError:
                        if isinstance(exc, CliError):
                            raise exc from None
                        raise
                    if (self.port, self.token) != prev or is_stale:
                        return self.call(path, data=data, query=query, timeout=timeout,
                                         idempotency_key=idempotency_key, _retried_stale=True,
                                         allow_session_refresh=allow_session_refresh)
                raise
            self._limit_socket(identity, deadline)
            sent = True
            headers = {"X-TeamUp-CLI-Token": self.token, "Content-Type": "application/json"}
            if idempotency_key:
                headers["Idempotency-Key"] = str(idempotency_key)
            conn.request(method, uri, body, headers=headers)
            self._limit_socket(identity, deadline)
            with conn.getresponse() as res:
                self._limit_socket(identity, deadline)
                raw = res.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise CliError("write_result_unknown" if method == "POST" else "response_too_large")
            try:
                parsed = json_object(raw.decode("utf-8"))
            except CliError:
                raise CliError("write_result_unknown" if method == "POST" else "invalid_json_object") from None
            if res.status >= 300 or parsed.get("ok") is not True:
                code = parsed.get("code")
                if not isinstance(code, str) or not re.fullmatch("[a-z0-9_]{1,80}", code) or self.token in code:
                    code = "workbench_rejected"
                hints = {
                    "spec_unknown_top_level_field": "spec 顶层支持 title、goal、scope、participants 或 cards，以及 leadRole、useProjectReadonlyMounts、rescueByLead、allowPartialAcceptance、modelOverrides、effortOverrides、executionModes。详见 dispatch --help。",
                    "invalid_cli_participants": "participants 必须包含主控，各角色唯一，每条有 role、paths、summary。",
                    "invalid_exclusive_path": "participants[].paths 仅支持安全相对路径、目录前缀及末尾 / 或 /**。",
                    "external_write_paths_required": "外部项目至少有一名写入端的 participants[].paths 需要包含文件或目录。",
                    "cli_write_paths_overlap": "participants[].paths 中存在重复或包含关系。",
                    "bad_card_timeout": "cards[].timeoutSeconds 须为 300 到 2700 秒的整数。",
                    "invalid_cli_card_depends_on": "cards[].dependsOn 须引用同批次内已存在的其他 cardId（无自环、无重复，最多 8 项）。",
                    "invalid_cli_card_depends_on_cycle": "cards[].dependsOn 存在循环依赖，请检查 DAG 有向无环图。",
                    "invalid_cli_card_verify_commands": "cards[].verifyCommands 仅允许 python/node/git 白名单命令，禁止 shell 元字符与 python -c；node 仅支持 `node --check <相对文件>` 或 `node <相对脚本> [参数]`（vite build 请用 `<temp>` 作 --outDir）。",
                }
                roles = {"codex", "antigravity", "kimicode", "kimiwork", "dsh", "opencode", "zcode", "codebuddy"}
                choices = roles | {"auto", "strict", "default", "turbo"}
                allowed_fields = {
                    "modelOverrides", "effortOverrides", "executionModes",
                    "cards", "cardId", "title", "summary", "paths",
                    "eligibleRoles", "maxAttempts", "verifyCommands", "timeoutSeconds", "handoffMode", "verifyPythonPath", "dependsOn",
                }
                details = {}
                for field, accepted in (("role", roles), ("field", allowed_fields),
                                        ("requested", choices), ("current", choices),
                                        ("activeRole", roles)):
                    value = parsed.get(field)
                    if field in parsed and (value is None or isinstance(value, str) and value in accepted):
                        details[field] = value
                missing = parsed.get("missingRoles")
                if isinstance(missing, list) and len(missing) <= len(roles) and all(
                        isinstance(role, str) and role in roles for role in missing):
                    details["missingRoles"] = missing
                excluded_roles = parsed.get("excludedRoles")
                if isinstance(excluded_roles, list) and len(excluded_roles) <= len(roles) and all(
                        isinstance(role, str) and role in roles for role in excluded_roles):
                    details["excludedRoles"] = excluded_roles
                card_id = parsed.get("cardId")
                if isinstance(card_id, str) and re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,47}", card_id):
                    details["cardId"] = card_id
                for int_key, hi in (("cardIndex", 16), ("length", 1_000_000), ("maxLength", 1_000_000)):
                    ival = parsed.get(int_key)
                    if type(ival) is int and 0 <= ival <= hi:
                        details[int_key] = ival
                raw_value = parsed.get("value")
                if isinstance(raw_value, str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", raw_value):
                    details["value"] = raw_value
                raw_reason = parsed.get("reason")
                if isinstance(raw_reason, str) and re.fullmatch(r"[a-z0-9_]{1,64}", raw_reason):
                    details["reason"] = raw_reason
                for list_key, pat, limit in (
                    ("allowed", r"[A-Za-z0-9._:/-]{1,128}", 32),
                    ("allowedExecutables", r"[A-Za-z0-9._-]{1,64}", 32),
                    ("unexpectedFields", r"[A-Za-z0-9_.-]{1,64}", 16),
                ):
                    items = parsed.get(list_key)
                    if (isinstance(items, list) and len(items) <= limit
                            and all(isinstance(item, str) and re.fullmatch(pat, item) for item in items)):
                        details[list_key] = items
                if path == "/api/cli/profile/import-legacy" and code == "profile_import_applied_persist_pending":
                    if parsed.get("applied") is True and parsed.get("profilePersisted") is False:
                        details.update(applied=True, profilePersisted=False)
                    confirmation = parsed.get("sha256")
                    if isinstance(confirmation, str) and re.fullmatch(r"[a-f0-9]{64}", confirmation):
                        details["sha256"] = confirmation
                cards = parsed.get("cards")
                if (code == "diff_card_selector_required" and isinstance(cards, list) and 1 < len(cards) <= 16
                        and all(isinstance(card, str) and re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,47}", card) for card in cards)):
                    details["cards"] = cards
                if code == "card_retry_pending_drain":
                    if parsed.get("state") == "draining":
                        details["state"] = "draining"
                    tref = parsed.get("taskRef")
                    if isinstance(tref, str) and re.fullmatch(r"TASK-[0-9A-F]{8}", tref):
                        details["taskRef"] = tref
                pending = parsed.get("pendingWorkers")
                if code == "cancel_stop_unconfirmed" and isinstance(pending, list) and len(pending) <= 32:
                    safe_pending = []
                    for item in pending:
                        if not isinstance(item, dict):
                            continue
                        safe_pending.append({
                            "role": str(item.get("role") or "")[:32],
                            "attempt": int(item.get("attempt") or 0) if type(item.get("attempt")) is int else 0,
                            "state": str(item.get("state") or "")[:32],
                            "leaseState": str(item.get("leaseState") or "")[:32],
                            "reason": str(item.get("reason") or "stop_unverified")[:48],
                        })
                    if safe_pending:
                        details["pendingWorkers"] = safe_pending
                scope = parsed.get("details")
                if (code in ("active_write_paths_conflict", "max_active_tasks_reached", "desktop_role_busy",
                             "cli_write_paths_overlap") and isinstance(scope, dict) and len(scope) <= 7):
                    keys = {"conflicts", "conflictingPaths", "conflictingTaskRefs", "activeTaskCount",
                            "maxActiveTasks", "busyRole", "conflictRef"}
                    safe_scope = {key: value for key, value in scope.items() if key in keys}
                    block = json.dumps(safe_scope, ensure_ascii=True)
                    if len(block) <= 12000 and self.token not in block:
                        details["details"] = safe_scope
                if code == "readonly_mount_source_reparse" and isinstance(scope, dict):
                    target = scope.get("resolvedTarget")
                    if isinstance(target, str) and len(target) <= 260 and self.token not in target:
                        details["details"] = {"resolvedTarget": target}
                if code == "controller_binding_required" and isinstance(scope, dict):
                    current = scope.get("current")
                    requested = scope.get("requested")
                    if current in ("codex", "antigravity") and requested in ("codex", "antigravity"):
                        details["details"] = {"current": current, "requested": requested,
                                              "suggestedFlag": f"--lead {current}"}
                hints.update({
                    "active_write_paths_conflict": "写域与其他任务或审批草案重叠，请调整路径后再提交。",
                    "max_active_tasks_reached": "活跃任务已达上限，请等当前任务收尾。",
                    "desktop_role_busy": "同一桌面端已有任务占用，请调整分工或等待交回。",
                })
                err_text = hints.get(code)
                if code in ("remote_preflight_blocked", "workspace_missing"):
                    raw_blockers = parsed.get("preflightBlockers")
                    if isinstance(raw_blockers, list):
                        safe_blockers = []
                        for b_item in raw_blockers[:64]:
                            if not isinstance(b_item, dict):
                                continue
                            b_code = b_item.get("code")
                            if not (isinstance(b_code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", b_code)):
                                continue
                            b_entry = {"code": b_code}
                            b_cid = b_item.get("cardId")
                            if isinstance(b_cid, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", b_cid):
                                b_entry["cardId"] = b_cid
                            b_imgs = b_item.get("images")
                            if (isinstance(b_imgs, list) and len(b_imgs) <= 32
                                    and all(isinstance(im, str) and re.fullmatch(r"[a-z0-9][a-z0-9._/:@-]{0,200}", im)
                                            for im in b_imgs)):
                                b_entry["images"] = list(b_imgs)
                            b_entry["message"] = _PREFLIGHT_BLOCKER_SAFE_MESSAGES.get(
                                b_code,
                                "预检未通过，请检查任务卡配置与隔离验证环境。",
                            )
                            safe_blockers.append(b_entry)
                        if safe_blockers:
                            details["preflightBlockers"] = safe_blockers
                        if len(raw_blockers) > 64:
                            details["preflightBlockersTotal"] = len(raw_blockers)
                            details["preflightBlockersOmitted"] = len(raw_blockers) - len(safe_blockers)
                    srv_err = parsed.get("error")
                    if (isinstance(srv_err, str) and 0 < len(srv_err) <= 500
                            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in srv_err)
                            and not (self.token and self.token in srv_err)):
                        err_text = srv_err
                    elif err_text is None:
                        err_text = (
                            "远程工作卡预检未通过，请查看 preflightBlockers 中的阻断明细。"
                            if code == "remote_preflight_blocked" else
                            "项目工作区目录不存在，无法派发代码任务。"
                        )
                raise CliError(code, err_text, details)
            return parsed
        except (OSError, UnicodeError, http.client.HTTPException):
            code = "write_result_unknown" if method == "POST" and sent else "workbench_unavailable"
            raise CliError(code) from None
        finally:
            conn.close()

    def wait_for_event(self, project_id, cursor, deadline):
        # SSE is an advisory wake-up only. Ignore data and confirm via /api/cli/tasks.
        for attempt in range(2):
            left = deadline - time.monotonic()
            if left <= 0:
                return
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=max(0.001, left))
            response = None
            try:
                try:
                    identity = self._prove_connection(conn, deadline)
                except (CliError, ConnectionRefusedError) as exc:
                    is_stale = isinstance(exc, CliError) and exc.code == "cli_session_stale"
                    if attempt == 0 and (is_stale or isinstance(exc, ConnectionRefusedError)):
                        prev = (self.port, self.token)
                        try:
                            self._reload_session()
                        except CliError:
                            return
                        if (self.port, self.token) != prev:
                            continue
                    return
                self._limit_socket(identity, deadline)
                query = {"stream": "1", "since": cursor, "project_id": project_id}
                conn.request("GET", "/api/events?" + urlencode(query),
                             headers={"X-TeamUp-CLI-Token": self.token, "Accept": "text/event-stream"})
                self._limit_socket(identity, deadline)
                response = conn.getresponse()
                if response.status != 200 or response.headers.get_content_type() != "text/event-stream":
                    return
                sequence = None
                while (left := deadline - time.monotonic()) > 0:
                    identity.settimeout(left)
                    line = response.readline(128 * 1024)
                    if not line or not line.endswith(b"\n"):
                        return
                    if re.fullmatch(rb"id: [0-9]{1,10}\r?\n", line):
                        sequence = int(line[4:].strip())
                    elif line in (b"\n", b"\r\n") and sequence is not None:
                        return sequence
                return
            except (OSError, http.client.HTTPException):
                return
            finally:
                if response is not None:
                    response.close()
                conn.close()


def probe_cli_ready(owner_pid, expected_port, timeout_sec=1.0, expected_data_dir=None):
    """Verify published CLI shim (`teamup.cmd` / `teamup`) + `cli-session.json` using exact
    Workbench rules and bounded loopback HMAC proof without triggering auto-start.
    Returns: 'ready' | 'recovering' | 'not_ready' | 'data_dir_mismatch'.
    """
    teamup_dir = _cli_session_dir()
    if teamup_dir is None:
        return "not_ready"
    shim = teamup_dir / ("teamup.cmd" if os.name == "nt" else "teamup")
    try:
        shim_st = shim.lstat()
        if (
            not stat.S_ISREG(shim_st.st_mode)
            or stat.S_ISLNK(shim_st.st_mode)
            or (getattr(shim_st, "st_file_attributes", 0) & 0x400)
            or (os.name != "nt" and not (shim_st.st_mode & 0o111))
        ):
            return "not_ready"
        shim_body = read_file(shim, 8192)
        if not shim_body.strip() or "teamup_cli.py" not in shim_body:
            return "not_ready"
    except (OSError, CliError):
        return "not_ready"

    wb = Workbench.__new__(Workbench)
    try:
        wb._reload_session()
    except (OSError, CliError):
        return "not_ready"
    sess_pid = getattr(wb, "pid", None)
    if type(sess_pid) is not int or sess_pid != int(owner_pid) or wb.port != int(expected_port):
        return "not_ready"
    if expected_data_dir:
        sess_dd = getattr(wb, "data_dir", None)
        if not sess_dd:
            return "data_dir_mismatch"
        try:
            if Path(sess_dd).expanduser().resolve() != Path(str(expected_data_dir)).expanduser().resolve():
                return "data_dir_mismatch"
        except OSError:
            return "data_dir_mismatch"

    bound = max(0.2, float(timeout_sec))
    deadline = time.monotonic() + bound
    conn = http.client.HTTPConnection("127.0.0.1", wb.port, timeout=bound)
    try:
        wb._prove_connection(conn, deadline=deadline)
        return "ready"
    except (TimeoutError, socket.timeout):
        return "recovering"
    except (CliError, OSError, http.client.HTTPException):
        return "not_ready"
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _current_final_record(task):
    approval = task.get("finalApproval")
    if isinstance(approval, dict):
        return {"kind": "accept", **{key: approval[key] for key in ("requestId", "state", "expiresAt")}}


WAIT_RECHECK_SECONDS = 4.0
_DRAFT_FAILURES = {"rejected", "expired", "stale"}


def _release_state_fingerprint(data_dir):
    if not data_dir:
        return None
    try:
        raw = (Path(str(data_dir)) / "release-state.json").read_bytes()
    except OSError:
        return None
    return hashlib.sha256(raw).hexdigest()


def _changed_failed_upgrade(data_dir, baseline):
    if not data_dir:
        return None
    try:
        raw = (Path(str(data_dir)) / "release-state.json").read_bytes()
    except OSError:
        return None
    if baseline is not None and hashlib.sha256(raw).hexdigest() == baseline:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    upgrade = payload.get("upgrade")
    if isinstance(upgrade, dict) and upgrade.get("state") == "failed":
        return upgrade
    return None


def _session_identity(wb):
    session = getattr(wb, "session", None)
    if isinstance(session, dict):
        return (session.get("pid"), session.get("port"), session.get("token"), session.get("dataDir"))
    return (getattr(wb, "pid", None), getattr(wb, "port", None),
            getattr(wb, "token", None), getattr(wb, "data_dir", None))


def _same_data_dir(actual, expected):
    if not expected:
        return True
    if not actual:
        return False
    try:
        return (Path(str(actual)).expanduser().resolve()
                == Path(str(expected)).expanduser().resolve())
    except OSError:
        return str(actual) == str(expected)


def _pinned_upgrade_status_verified(wb, st, *, pid, port, token, expected_data_dir):
    if not isinstance(st, dict) or st.get("pid") != pid:
        return False
    try:
        wb._reload_session()
    except CliError:
        return False
    cur_pid, cur_port, cur_token, cur_data_dir = _session_identity(wb)
    if cur_pid != pid or cur_port != port or cur_token != token:
        return False
    if not cur_data_dir and isinstance(getattr(wb, "session", None), dict):
        cur_data_dir = getattr(wb, "data_dir", None)
    return _same_data_dir(cur_data_dir, expected_data_dir)


def _wait_admin_request(req_id, args, wb):
    if args.until not in ("approved", "terminal"):
        raise CliError("invalid_wait_until", "策略/主控审批单仅支持 --until approved 或 terminal")
    started = time.monotonic()
    deadline = started + args.timeout
    last_state = "pending"

    def output(ok, event, **extra):
        return {
            "ok": ok, "event": event, "requestId": req_id, "taskRef": req_id,
            "elapsedSeconds": round(time.monotonic() - started, 3), **extra,
        }

    while (left := deadline - time.monotonic()) > 0:
        try:
            history = wb.call("/api/approvals/history", query={"task_ref": req_id, "limit": 5},
                              timeout=min(WAIT_RECHECK_SECONDS, left))
        except CliError as exc:
            if exc.code not in ("workbench_unavailable", "draft_unavailable", "draft_status_unavailable"):
                raise
        else:
            items = history.get("items") or []
            matched = next(
                (item for item in items if isinstance(item, dict)
                 and (item.get("request_id") == req_id or item.get("requestId") == req_id or item.get("id") == req_id)),
                None,
            )
            if matched is not None:
                outcome = str(matched.get("outcome") or "").lower()
                if outcome in ("approved", "used"):
                    return output(True, "approved", outcome=outcome, kind=matched.get("kind"))
                if outcome in ("rejected", "expired", "stale", "cancelled"):
                    if args.until == "terminal":
                        return output(True, outcome, outcome=outcome, kind=matched.get("kind"))
                    return output(False, outcome, code="approval_" + outcome, outcome=outcome, kind=matched.get("kind"))
                if outcome:
                    last_state = outcome
        time.sleep(min(WAIT_RECHECK_SECONDS, max(0.0, deadline - time.monotonic())))
    return output(False, "timeout", code="wait_timeout", lastState=last_state)


def wait_task(args, wb):
    if not 1 <= args.timeout <= 3600:
        raise CliError("invalid_wait_timeout", "timeout 须为 1 至 3600 秒")
    target = getattr(args, "task", None) or getattr(args, "request_id", None) or ""
    if re.fullmatch(r"adminreq-[0-9a-fA-F]{32}", target):
        return _wait_admin_request(target.lower(), args, wb)
    if not re.fullmatch(r"start-[0-9a-fA-F]{32}|TASK-[0-9A-F]{8}", target):
        raise CliError("invalid_wait_task")
    args.task = target
    started = time.monotonic()
    deadline = started + args.timeout
    fields = ("taskRef", "projectId", "startRequestId", "startState", "phase", "collectReady", "branches")
    last = {**dict.fromkeys(fields), "taskRef": args.task, "branches": []}
    last_state, cursor = "unknown", 0

    def output(ok, event, **extra):
        return {"ok": ok, "event": event, **last, "elapsedSeconds": round(time.monotonic() - started, 3), **extra}

    while (left := deadline - time.monotonic()) > 0:
        try:
            state = wb.call("/api/cli/tasks", query={"task": args.task, "wait": "1"},
                            timeout=min(WAIT_RECHECK_SECONDS, left))
        except CliError as exc:
            if exc.code not in ("workbench_unavailable", "draft_unavailable", "draft_status_unavailable"):
                raise
        else:
            task = state["task"]
            last.update({key: task[key] for key in fields if key in task})
            approval = _current_final_record(task)
            if approval:
                last.update(finalApproval=task["finalApproval"], approvals=[approval])
            else:
                last.pop("finalApproval", None)
                last.pop("approvals", None)
            last.update({key: task[key] for key in ("cards", "poolTerminal", "partialSuccess", "passedCount",
                                                    "failedCount", "totalCards") if key in task})
            start = task.get("startState")
            pref = task.get("taskRef") or ""
            phase = task.get("phase")
            terminal = (start if start in _DRAFT_FAILURES else task.get("terminalState") or {
                "已验收": "accepted", "已验收 · 当前待核": "accepted", "已取消": "cancelled",
                "工单已结束 · 未验收": "failed",
            }.get(phase))
            if terminal not in _DRAFT_FAILURES | {"accepted", "cancelled", "failed"}:
                terminal = None
            approved = (
                bool(re.fullmatch(r"TASK-[0-9A-F]{8}", pref))
                and start not in ("pending", "pending_approval", "queued", "cancelled", "failed")
                and terminal not in ("cancelled", "failed")
                and (start == "committed" or args.task.startswith("TASK-"))
            )
            collect_ready = task.get("collectReady") is True
            last_state = terminal or ("collect_ready" if collect_ready else start or ("committed" if approved else "unknown"))
            if args.until == "terminal" and terminal:
                return output(True, terminal)
            if terminal in _DRAFT_FAILURES:
                return output(False, terminal, code="draft_" + terminal)
            if terminal == "cancelled":
                return output(False, terminal, code="task_cancelled")
            if terminal == "failed":
                code = task.get("failureCode")
                if code not in ("all_cards_failed", "pool_partial_disallowed", "all_workers_blocked"):
                    code = "pool_failed"
                return output(False, terminal, code=code)
            if args.until == "approved" and (approved or start == "queued"):
                return output(True, "queued" if start == "queued" else "approved")
            if args.until == "accepted" and terminal == "accepted":
                return output(True, "accepted")
            if args.until == "collect_ready" and (collect_ready or terminal == "accepted"):
                return output(True, "collect_ready")
            if args.until in ("collect_ready", "accepted") and task.get("poolTerminal") is True:
                if task.get("passedCount") == 0:
                    return output(False, "blocked", code="all_cards_failed", lastState="blocked")
                if task.get("partialSuccess") and task.get("poolAllowsPartial") is False:
                    return output(False, "blocked", code="pool_partial_disallowed", lastState="blocked")
            if args.until == "collect_ready" and "poolTerminal" not in task:
                branches = last["branches"]
                workers = [branch for branch in branches if branch.get("writeRequired") is True]
                if (workers and all(type(branch.get("writeRequired")) is bool for branch in branches)
                        and all(worker["state"] in ("blocked", "needs-verification") for worker in workers)):
                    return output(False, "blocked", code="all_workers_blocked", lastState="blocked")
            hint = state.get("eventCursor")
            if type(hint) is int and 0 <= hint < 10**10:
                cursor = max(cursor, hint)
        tick = min(deadline, time.monotonic() + WAIT_RECHECK_SECONDS)
        if last["projectId"] and tick > time.monotonic():
            sequence = wb.wait_for_event(last["projectId"], cursor, tick)
            if type(sequence) is int and sequence > cursor:
                cursor = sequence
                continue
        time.sleep(max(0, tick - time.monotonic()))
    return output(False, "timeout", code="wait_timeout", lastState=last_state)


def quota_summary(pools):
    renewal = pools.get("kimiRenewal") or {}
    return {
        "bindings": pools.get("bindings") or pools.get("roleBindings") or {},
        "quotaSummary": {
            pool_id: {"title": entry.get("title"), "status": entry.get("status"),
                      **({"note": entry["errorNote"]} if entry.get("errorNote") in (
                          "credential_rejected_401", "credential_refresh_pending", "credential_refresh_in_progress",
                      ) else {}),
                      **({"errorCode": renewal["errorCode"]} if (
                          pool_id == renewal.get("poolId") and renewal.get("state") == "failed"
                          and renewal.get("errorCode")
                      ) else {}),
                      "windows": [{"name": row.get("name"), "remainingPercent": row.get("pct")}
                                  for row in entry.get("subPools", [])]}
            for pool_id, entry in (pools.get("pools") or {}).items()
        },
    }


def _write_json_line(payload_obj, wb=None):
    text = json.dumps(payload_obj, ensure_ascii=False, allow_nan=False)
    token = getattr(wb, "token", None) if wb is not None else None
    if isinstance(token, str) and token:
        text = text.replace(token, "[redacted]")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(text.encode("utf-8") + b"\n")
        buf.flush()
    else:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()


def run(args, wb):
    if args.command == "wait":
        return wait_task(args, wb)
    if args.command == "reload":
        if sum(bool(flag) for flag in (args.status, args.drain_only, args.cancel)) > 1:
            raise CliError("invalid_arguments")
        if args.wait and (args.status or args.drain_only or args.cancel):
            raise CliError("invalid_arguments")
        timeout_sec = getattr(args, "timeout", 1800)
        if type(timeout_sec) is not int or not 5 <= timeout_sec <= 7200:
            raise CliError("invalid_arguments", "timeout 须为 5 至 7200 秒")
        reason = str(getattr(args, "reason", "") or "").strip()[:160]
        if args.status:
            return wb.call("/api/ops/upgrade-status")
        if args.cancel:
            return wb.call("/api/ops/drain", data={"action": "cancel"})
        if args.drain_only:
            return wb.call("/api/ops/drain", data={
                "action": "start", "reload": False, "reason": reason, "timeoutSeconds": timeout_sec,
            })
        session = getattr(wb, "session", None)
        old_pid = session.get("pid") if isinstance(session, dict) else getattr(wb, "pid", None)
        old_data_dir = getattr(wb, "data_dir", None)
        if not old_data_dir and isinstance(session, dict):
            old_data_dir = session.get("dataDir")
        old_data_dir = str(old_data_dir).strip() if old_data_dir else None
        baseline = _release_state_fingerprint(old_data_dir)
        response = wb.call("/api/ops/drain", data={
            "action": "start", "reload": True, "reason": reason, "timeoutSeconds": timeout_sec,
        })
        if not args.wait:
            return response
        deadline = time.monotonic() + timeout_sec
        last_watch = time.monotonic()

        def failed_upgrade_result():
            failed = _changed_failed_upgrade(old_data_dir, baseline)
            if failed is None:
                return None
            return {
                "ok": False, "reloaded": False, "code": "reload_failed",
                "reason": str(failed.get("reason") or ""), "oldPid": old_pid,
            }

        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            failed = failed_upgrade_result()
            if failed is not None:
                return failed
            advanced = False
            try:
                wb._reload_session()
            except CliError:
                pass
            else:
                new_pid, new_port, new_token, _ = _session_identity(wb)
                if new_pid is not None and new_pid != old_pid:
                    advanced = True
                    if type(new_port) is int:
                        left = deadline - time.monotonic()
                        if left > 0:
                            probe = probe_cli_ready(
                                new_pid, new_port,
                                timeout_sec=min(1.0, max(0.2, left)),
                                expected_data_dir=old_data_dir,
                            )
                            if probe == "ready":
                                failed = failed_upgrade_result()
                                if failed is not None:
                                    return failed
                                left = deadline - time.monotonic()
                                if left <= 0:
                                    break
                                st = None
                                try:
                                    st = wb.call(
                                        "/api/ops/upgrade-status",
                                        timeout=min(5.0, max(0.5, left)),
                                        allow_session_refresh=False,
                                    )
                                except CliError as exc:
                                    if exc.code not in ("workbench_unavailable", "cli_session_stale"):
                                        raise
                                if st is not None:
                                    failed = failed_upgrade_result()
                                    if failed is not None:
                                        return failed
                                    if _pinned_upgrade_status_verified(
                                        wb, st,
                                        pid=new_pid, port=new_port, token=new_token,
                                        expected_data_dir=old_data_dir,
                                    ):
                                        state = st.get("state")
                                        rollback_active = bool(st.get("rollbackActive"))
                                        if state == "reloading":
                                            pass
                                        elif state == "rolled_back" or rollback_active:
                                            return {
                                                "ok": False, "reloaded": False, "rolledBack": True,
                                                "code": "reload_rolled_back", "oldPid": old_pid,
                                                "pid": new_pid, "version": st.get("version"),
                                                "deploymentId": st.get("deploymentId"),
                                                "upgradeStatus": st,
                                            }
                                        elif state == "failed":
                                            return {
                                                "ok": False, "reloaded": False, "code": "reload_failed",
                                                "reason": str(st.get("reason") or ""), "oldPid": old_pid,
                                            }
                                        elif (
                                            state == "idle"
                                            and not rollback_active
                                            and st.get("supervisedAccepted") is True
                                        ):
                                            return {
                                                "ok": True, "reloaded": True, "oldPid": old_pid,
                                                "pid": new_pid, "version": st.get("version"),
                                                "deploymentId": st.get("deploymentId"),
                                                "upgradeStatus": st,
                                            }
            if not advanced:
                now = time.monotonic()
                if now - last_watch >= 1.0:
                    last_watch = now
                    left = deadline - time.monotonic()
                    if left > 0:
                        identity = (
                            getattr(wb, "port", None), getattr(wb, "token", None),
                            getattr(wb, "pid", None),
                        )
                        try:
                            old_st = wb.call(
                                "/api/ops/upgrade-status",
                                timeout=min(1.0, max(0.2, left)),
                            )
                        except CliError:
                            old_st = None
                        if (getattr(wb, "port", None), getattr(wb, "token", None),
                                getattr(wb, "pid", None)) != identity:
                            old_st = None
                        if isinstance(old_st, dict):
                            state = old_st.get("state")
                            if state == "idle":
                                return {
                                    "ok": False, "reloaded": False,
                                    "code": "reload_cancelled", "oldPid": old_pid,
                                }
                            if state == "failed":
                                return {
                                    "ok": False, "reloaded": False, "code": "reload_failed",
                                    "reason": str(old_st.get("reason") or ""), "oldPid": old_pid,
                                }
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(0.25, left))
        return {"ok": False, "code": "reload_wait_timeout", "oldPid": old_pid}
    if args.command == "worker-protocol":
        return load_worker_protocol_spec()
    if args.command == "memory":
        pid = quote(str(args.project), safe="")
        base = f"/api/projects/{pid}/memory"
        if args.action == "list":
            query = {"include_invalidated": "1"} if args.include_invalidated else None
            return wb.call(base, query=query)
        mid = quote(str(args.id), safe="")
        return wb.call(f"{base}/{mid}/invalidate", data={"reason": args.reason or "manual"})
    if args.command == "status":
        card = wb.call("/api/ops/status").get("statusCard", {})
        pending = wb.call("/api/drafts/pending")
        hosts = card.get("hosts") or {}
        return {
            "ok": True, "deploymentId": card.get("deploymentId"), "servicesOk": card.get("servicesOk"),
            "approvalReady": card.get("approvalReady"), "approvalReadinessSource": card.get("approvalReadinessSource"),
            "approvalPolicy": card.get("approvalPolicy"), "controlRole": card.get("controlRole"),
            "sandboxMode": bool(card.get("sandboxMode")), "cliVersions": card.get("cliVersions") or {},
            "cli": {**((card.get("cliHealth") or {}).get("roles") or {}),
                                           "kimiwork": hosts.get("kimiwork") if isinstance(hosts, dict) else None},
            "pendingDraftsCount": len(pending.get("drafts") or []),
            "activeTasks": card.get("activeTasks") or [],
            "runningRoles": card.get("runningRoles") or {},
            **quota_summary(wb.call("/api/quota-pools")),
        }
    if args.command == "policy":
        target = "auto" if args.policy == "default" else args.policy
        reason = str(args.reason or "").strip()[:240]
        key = args.idempotency_key
        if key is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,112}", key):
            raise CliError("invalid_idempotency_key")
        status_resp = wb.call("/api/ops/status")
        card = status_resp.get("statusCard") if isinstance(status_resp.get("statusCard"), dict) else {}
        current = card.get("approvalPolicy")
        if key is None and current == target:
            return {"ok": True, "alreadyCurrent": True, "approvalPolicy": target, "targetPolicy": target, "state": "current"}
        raw_key = key or uuid.uuid4().hex
        idem = f"cli-policy-{raw_key}"
        res = wb.call(
            "/api/policy/request",
            data={"target_policy": target, "requested_by": "cli", "reason": reason},
            idempotency_key=idem,
        )
        return {**res, "currentPolicy": current, "targetPolicy": target, "requiresHighIl": True, "idempotencyKey": raw_key}
    if args.command == "controller":
        target = args.role
        project_id = str(args.project).strip()
        if not re.fullmatch(r"proj-[a-zA-Z0-9_-]{1,64}", project_id):
            raise CliError("bad_project_id")
        key = args.idempotency_key
        if key is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,112}", key):
            raise CliError("invalid_idempotency_key")
        status_resp = wb.call("/api/ops/status")
        card = status_resp.get("statusCard") if isinstance(status_resp.get("statusCard"), dict) else {}
        current = card.get("controlRole")
        if key is None and current == target:
            return {"ok": True, "alreadyCurrent": True, "controlRole": target, "targetRole": target, "state": "current"}
        raw_key = key or uuid.uuid4().hex
        idem = f"cli-ctrl-{raw_key}"
        res = wb.call(
            "/api/lead/controller/request",
            data={"target_role": target, "project_id": project_id},
            idempotency_key=idem,
        )
        return {**res, "currentRole": current, "targetRole": target, "requiresHighIl": True, "idempotencyKey": raw_key}
    if args.command == "profile":
        payload = {} if args.source is None else {"source": args.source}
        if args.apply:
            if not re.fullmatch(r"[a-f0-9]{64}", args.confirm_sha256 or ""):
                raise CliError("profile_import_confirmation_required", "Run preview and confirm its SHA-256.")
            payload["confirmation"] = args.confirm_sha256
        elif args.confirm_sha256:
            raise CliError("profile_import_apply_required")
        return wb.call("/api/cli/profile/import-legacy", data=payload)
    if args.command == "projects":
        if args.action == "mounts":
            endpoint = "/api/projects/readonly-mounts"
            if args.mount_action == "list":
                return wb.call(endpoint, query={"project_id": args.project})
            mounts = []
            for spec in getattr(args, "mount", ()):
                target, separator, source = spec.partition("=")
                if not separator or not target or not source:
                    raise CliError("invalid_readonly_mounts")
                mounts.append({"target": target, "source": source})
            return wb.call(endpoint, data={"project_id": args.project, "readonlyMounts": mounts})
        create_mounts = []
        for spec in getattr(args, "readonly_mount", ()):
            if "=" in spec:
                target, _, source = spec.partition("=")
                if not target or not source:
                    raise CliError("invalid_readonly_mounts")
                create_mounts.append({"target": target, "source": source})
            elif spec:
                create_mounts.append({"target": spec, "source": spec})
            else:
                raise CliError("invalid_readonly_mounts")
        return wb.call("/api/projects", data=None if args.action == "list" else {
            "name": args.name, "workspace_path": args.workspace,
            **({"readonlyMounts": create_mounts} if create_mounts else {}),
        })
    if args.command == "models":
        models = wb.call("/api/models")
        roles = models.get("roles") or {}
        if args.role and args.role not in roles:
            raise CliError("unknown_role")
        if args.action == "list":
            modes = wb.call("/api/hosts/mode").get("roles") or {}
            selected = {args.role: roles[args.role]} if args.role else roles
            return {**models, "roles": {
                role: {**entry, "execution": modes.get(role)} for role, entry in selected.items()
            }}
        if args.model is None and args.effort is None and args.mode is None:
            raise CliError("model_change_required")
        result = {"ok": True}
        if args.model is not None or args.effort is not None:
            previous = roles[args.role]
            model = args.model if args.model is not None else previous.get("selectedModel")
            effort = args.effort if args.effort is not None else (
                previous.get("workbenchEffortOverride") if args.model is None else None
            )
            result["model"] = wb.call("/api/models/default", data={
                "role": args.role, "model": None if model == "default" else model,
                "effort": None if effort == "default" else effort,
            })
        if args.mode is not None:
            try:
                result["mode"] = wb.call("/api/hosts/mode", data={"role": args.role, "mode": args.mode})
            except CliError as exc:
                if "model" in result:
                    return {**result, "ok": False, "code": exc.code, "error": "Model applied. Mode unconfirmed."}
                raise
        return result
    if args.command == "dispatch":
        if getattr(args, "wait", False) and args.dry_run:
            raise CliError("invalid_arguments", "--wait 不可与 --dry-run 同时使用")
        if getattr(args, "wait", False):
            wait_timeout = getattr(args, "wait_timeout", 1800)
            if type(wait_timeout) is not int or not 1 <= wait_timeout <= 3600:
                raise CliError("invalid_wait_timeout", "wait-timeout 须为 1 至 3600 秒")
        key = args.idempotency_key
        if key is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", key):
            raise CliError("invalid_idempotency_key")
        key = key or uuid.uuid4().hex
        digest = hashlib.sha256(("teamup.cli:" + key).encode()).hexdigest()[:32]
        data = {"projectId": args.project, "dryRun": args.dry_run, "requestId": "start-" + digest}
        if args.lead is not None:
            data["leadRole"] = args.lead
        if args.approval_mode:
            data["approvalMode"] = args.approval_mode
        notify_obj = {}
        if getattr(args, "notify_url", None) is not None:
            notify_obj["webhookUrl"] = args.notify_url
        if getattr(args, "notify_bridge_alias", None) is not None:
            notify_obj["bridgeAlias"] = args.notify_bridge_alias
        if notify_obj:
            data["notify"] = notify_obj
        if args.spec_file:
            data["spec"] = json_object(read_file(args.spec_file, 128 * 1024, size_error="spec_file_too_large_max_128_kib"))
        else:
            data["prompt"] = args.prompt if args.prompt is not None else read_file(
                args.prompt_file, 4 * 8000 + 3, size_error="prompt_too_long_max_8000")
            if len(data["prompt"].strip()) > 8000:
                raise CliError("prompt_too_long_max_8000")
        try:
            dispatch_out = {**wb.call("/api/cli/dispatch", data=data), "idempotencyKey": key}
        except CliError as exc:
            return {"ok": False, "code": exc.code, "error": exc.error, "requestId": data["requestId"],
                    "idempotencyKey": key, **exc.details}
        if getattr(args, "wait", False) and dispatch_out.get("ok") is True:
            _write_json_line(dispatch_out, wb)
            if dispatch_out.get("state") in ("pending", "pending_approval", "cancelled"):
                target = dispatch_out.get("requestId") or dispatch_out.get("taskRef")
            else:
                target = dispatch_out.get("taskRef") or dispatch_out.get("requestId")
            wait_ns = argparse.Namespace(
                task=target,
                request_id=None,
                until=getattr(args, "wait_until", "collect_ready"),
                timeout=getattr(args, "wait_timeout", 1800),
            )
            try:
                wait_out = wait_task(wait_ns, wb)
            except CliError as exc:
                return {
                    "ok": False,
                    "code": exc.code,
                    "error": exc.error,
                    "dispatch": dispatch_out,
                    "idempotencyKey": key,
                    **exc.details,
                }
            except KeyboardInterrupt:
                return {
                    "ok": False,
                    "code": "wait_interrupted",
                    "error": "等待已由用户中断",
                    "interrupted": True,
                    "dispatch": dispatch_out,
                    "idempotencyKey": key,
                }
            return {**wait_out, "dispatch": dispatch_out, "idempotencyKey": key}
        return dispatch_out
    if args.command == "task":
        if args.action == "list":
            query = {"list": "1", "archived": "1" if args.archived else "0"}
            if args.project:
                query["project_id"] = args.project
            return wb.call("/api/cli/tasks", query=query)
        if args.action == "create-pr":
            if not re.fullmatch(r"(?:TASK-[A-F0-9]{8}|start-[0-9a-fA-F]{32})", args.task):
                raise CliError("bad_task_query")
            payload = {
                "baseBranch": args.base,
                "draft": bool(args.draft),
                "dryRun": bool(args.dry_run),
            }
            if args.head is not None:
                payload["headBranch"] = args.head
            if args.title is not None:
                payload["title"] = args.title
            if args.body is not None:
                payload["body"] = args.body
            return wb.call(
                "/api/tasks/" + quote(args.task, safe="") + "/create-pr",
                data=payload,
            )
        if args.action == "inspect":
            if not re.fullmatch(r"(?:TASK-[A-F0-9]{8}|start-[0-9a-fA-F]{32})", args.task):
                raise CliError("bad_task_query")
            query = {"task": args.task, "inspect": "1", "full" if args.full else "compact": "1"}
            if args.card is not None:
                if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", args.card):
                    raise CliError("bad_task_query")
                query["card"] = args.card
            return wb.call("/api/cli/tasks", query=query)
        if args.action == "retry-failed":
            if not re.fullmatch(r"TASK-[A-F0-9]{8}", args.task):
                raise CliError("bad_task_query")
            result = wb.call("/api/cli/tasks", query={"task": args.task, "retry_failed": "1"})
            if (result.get("taskRef") != args.task or result.get("leadRole") not in ("codex", "antigravity")
                    or not re.fullmatch(r"proj-[a-zA-Z0-9_-]{1,64}", str(result.get("projectId") or ""))
                    or not isinstance(result.get("spec"), dict)):
                raise CliError("retry_spec_unavailable")
            if args.dry_run:
                result["preview"] = wb.call("/api/cli/dispatch", data={
                    "projectId": result["projectId"], "leadRole": result["leadRole"], "dryRun": True,
                    "requestId": "start-" + uuid.uuid4().hex, "spec": result["spec"],
                })
            if args.out is not None:
                content = json.dumps(result["spec"], ensure_ascii=False, indent=2, allow_nan=False) + "\n"
                if getattr(wb, "token", None) and wb.token in content:
                    raise CliError("retry_spec_unavailable")
                write_new_file(Path(args.out), content.encode("utf-8"), kind="retry")
                result["out"] = str(Path(args.out))
            return result
        if args.action == "accept":
            if not re.fullmatch(r"TASK-[A-F0-9]{8}", args.task):
                raise CliError("bad_final_reapply")
            return wb.call("/api/tasks/" + quote(args.task, safe="") + "/manage", data={"action": "accept"})
        if args.action == "retry-card":
            if (not re.fullmatch(r"TASK-[A-F0-9]{8}", args.task)
                    or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,47}", args.card)
                    or len(args.reason) > 240):
                raise CliError("bad_card_retry")
            timeout_sec = getattr(args, "timeout", 15)
            if type(timeout_sec) is not int or not 0 <= timeout_sec <= 30:
                raise CliError("bad_card_retry", "timeout 须为 0 至 30 秒")
            payload = {"action": "retry_card", "card_id": args.card, "reason": args.reason, "wait_timeout": timeout_sec}
            if getattr(args, "exclude_role", None):
                payload["exclude_role"] = args.exclude_role
            return wb.call("/api/tasks/" + quote(args.task, safe="") + "/manage",
                           data=payload, timeout=max(35, timeout_sec + 15))
        if args.action == "cancel":
            if not re.fullmatch(r"start-[A-Fa-f0-9]{32}|TASK-[A-F0-9]{8}", args.task) or len(args.reason) > 240:
                raise CliError("bad_task_cancel")
            timeout_sec = getattr(args, "timeout", 15)
            if type(timeout_sec) is not int or not 0 <= timeout_sec <= 30:
                raise CliError("bad_task_cancel", "timeout 须为 0 至 30 秒")
            return wb.call("/api/tasks/" + quote(args.task, safe="") + "/manage",
                           data={"action": "cancel", "reason": args.reason, "wait_timeout": timeout_sec},
                           timeout=max(35, timeout_sec + 15))
        query = {"task": args.task} if args.task else {}
        lookup = wb.call("/api/cli/tasks", query=query)
        if args.action == "status" and "task" not in lookup and isinstance(lookup.get("activeTasks"), list):
            return {"ok": True, "activeTasks": lookup["activeTasks"], "hint": "请用 --task 指定要查看的任务。"}
        if args.action == "tail":
            task = lookup["task"]
            pool = task.get("dispatchPool") if isinstance(task.get("dispatchPool"), dict) else {}
            raw_cards = pool.get("cards") if isinstance(pool.get("cards"), list) else (task.get("cards") or [])
            card_filter = getattr(args, "card", None)
            now_ms = int(time.time() * 1000)
            items = []
            for card in raw_cards:
                if not isinstance(card, dict):
                    continue
                if card_filter and card.get("cardId") != card_filter:
                    continue
                lp = card.get("liveProgress") if isinstance(card.get("liveProgress"), dict) else {}
                started_at = card.get("startedAt")
                ended_at = card.get("endedAt")
                elapsed = lp.get("elapsedSec")
                if elapsed is None and isinstance(started_at, int):
                    elapsed = round(max(0, ((ended_at or now_ms) - started_at)) / 1000.0, 1)
                items.append({
                    "cardId": card.get("cardId"),
                    "status": card.get("status"),
                    "assignedRole": card.get("assignedRole"),
                    "attempt": card.get("attempt"),
                    "maxAttempts": card.get("maxAttempts"),
                    "elapsedSec": elapsed,
                    "reasonCode": card.get("reasonCode"),
                    "reasonZh": card.get("reasonZh"),
                    **({"rescueSkippedReason": card["rescueSkippedReason"]} if card.get("rescueSkippedReason") else {}),
                    "liveProgress": lp or None,
                })
            if card_filter and not items:
                raise CliError("card_not_found")
            return {
                "ok": True,
                "taskRef": task.get("taskRef"),
                "phase": task.get("phase"),
                "collectReady": task.get("collectReady"),
                "counts": pool.get("counts"),
                "roleHealth": pool.get("roleHealth") or {},
                "cards": items,
            }
        if args.action == "status":
            task = lookup["task"]
            if getattr(args, "compact", False):
                pool = task.get("dispatchPool") if isinstance(task.get("dispatchPool"), dict) else {}
                raw_cards = pool.get("cards") if isinstance(pool.get("cards"), list) else (task.get("cards") or [])
                now_ms = int(time.time() * 1000)
                compact_cards = []
                for card in raw_cards:
                    if not isinstance(card, dict):
                        continue
                    lp = card.get("liveProgress") if isinstance(card.get("liveProgress"), dict) else {}
                    started_at = card.get("startedAt")
                    ended_at = card.get("endedAt")
                    elapsed = lp.get("elapsedSec")
                    if elapsed is None and isinstance(started_at, int):
                        elapsed = round(max(0, ((ended_at or now_ms) - started_at)) / 1000.0, 1)
                    entry = {
                        "cardId": card.get("cardId"),
                        "status": card.get("status"),
                        "assignedRole": card.get("assignedRole"),
                        "attempt": card.get("attempt"),
                        "maxAttempts": card.get("maxAttempts"),
                        "elapsedSec": elapsed,
                        "reasonCode": card.get("reasonCode"),
                        "reasonZh": card.get("reasonZh"),
                    **({"rescueSkippedReason": card["rescueSkippedReason"]} if card.get("rescueSkippedReason") else {}),
                        "commitSha": card.get("commitSha"),
                        **({"verifyFailure": card["verifyFailure"]} if "verifyFailure" in card else {}),
                    }
                    if lp:
                        entry["liveProgress"] = {
                            k: lp[k] for k in ("elapsedSec", "cpuSeconds", "outputBytes", "fsChanges", "lastActivityAt", "lastTool")
                            if k in lp
                        }
                    compact_cards.append(entry)
                return {
                    "ok": True,
                    "compact": True,
                    "taskRef": task.get("taskRef"),
                    "projectId": task.get("projectId"),
                    "title": task.get("title"),
                    "phase": task.get("phase"),
                    "startState": task.get("startState"),
                    "collectReady": task.get("collectReady"),
                    "poolTerminal": task.get("poolTerminal"),
                    "counts": pool.get("counts"),
                    "roleHealth": pool.get("roleHealth") or {},
                    "cards": compact_cards,
                }
            if task["taskRef"].startswith(("TASK-", "start-")):
                history = wb.call("/api/approvals/history", query={
                    "project_id": task["projectId"], "task_ref": task["taskRef"], "limit": 50,
                })
                approvals = history.get("items") or []
                current_final = _current_final_record(task)
                if current_final:
                    approvals = [current_final, *(item for item in approvals
                                                  if (item.get("requestId") or item.get("request_id")) != current_final["requestId"])]
                lookup["approvals"] = approvals
            if task["taskRef"].startswith("TASK-"):
                try:
                    lookup["conclusions"] = wb.call(
                        "/api/tasks/" + quote(task["taskRef"], safe="") + "/conclusions",
                        query={"project_id": task["projectId"]},
                    ).get("conclusions", [])
                except CliError as exc:
                    if exc.code != "conclusions_not_found":
                        raise
            return lookup
        task = lookup["task"]
        path = "/api/tasks/" + quote(task["taskRef"], safe="")
        if args.action == "say":
            return wb.call(path + "/messages", data={"body": args.message, "project_id": task["projectId"]})
        data = {"action": args.action, "project_id": task["projectId"]}
        if args.action == "rename":
            data["title"] = args.title
        return wb.call(path + "/manage", data=data)
    if args.command == "export":
        path = Path(args.out)
        if os.name == "nt" and (path.is_reserved() or any(":" in part for part in path.parts if part != path.anchor)):
            raise CliError("invalid_export_path")
        query = {"task": args.task}
        if args.role is not None:
            query["role"] = args.role
        if args.card is not None:
            query["card"] = args.card
        result = wb.call("/api/cli/export", query=query)
        try:
            bundle = base64.b64decode(result["bundleBase64"], validate=True)
            sha = hashlib.sha256(bundle).hexdigest()
            if (not bundle.startswith((b"# v2 git bundle\n", b"# v3 git bundle\n"))
                    or not isinstance(result["sha256"], str) or sha != result["sha256"].lower()):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise CliError("invalid_export_bundle") from None
        write_new_file(path, bundle, kind="export")
        return {"ok": True, "out": str(path), "sha256": sha, "bytes": len(bundle), "refs": result.get("refs", {})}
    if args.command == "pr":
        if args.action != "review":
            raise CliError("invalid_arguments")
        repo = str(args.repo or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or ".." in repo:
            raise CliError("invalid_repo")
        if type(args.pr) is not int or args.pr <= 0:
            raise CliError("invalid_pr_number")
        payload = {
            "repo": repo,
            "prNumber": args.pr,
            "headSha": str(getattr(args, "sha", "") or "").strip(),
            "dryRun": bool(args.dry_run),
        }
        return wb.call("/api/ops/pr-review", data=payload)
    if args.command == "diff":
        selector = {"card": args.card} if args.card is not None else {"role": args.role}
        if args.file is not None:
            selector["file"] = args.file
        result = wb.call("/api/diff", query={"task_ref": args.task, "mode": "readable", **selector})
        if not args.text:
            return result
        stats, patches = [], []
        for entry in result.get("files", []):
            status, path = entry["status"], entry["path"]
            additions, deletions = entry.get("additions", 0), entry.get("deletions", 0)
            stats.append(f"{status} {path} (+{additions}/-{deletions})"
                         + (" [truncated]" if entry.get("truncated") else ""))
            patch = entry.get("unified", entry.get("diff", "")).strip("\n")
            patches.append(patch or f"[{entry.get('omittedReason') or 'no_text_changes'}] {path}")
        return {"ok": True, "text": "\n\n".join(("\n".join(["--stat", *stats]), *patches)),
                "truncated": bool(result.get("truncated"))}
    return {"ok": True, **quota_summary(wb.call("/api/quota-pools/refresh", data={}))}


def main(argv=None):
    wb = None
    try:
        args = parser().parse_args(argv)
        if args.skill:
            repo_root = Path(__file__).resolve().parents[1]
            src_root = str(repo_root / "src")
            if not sys.path or sys.path[0] != src_root:
                sys.path.insert(0, src_root)
            from teamupd.cli_versions import load_bundled_skill_markdown
            try:
                markdown = load_bundled_skill_markdown(repo_root=repo_root)
            except OSError as exc:
                raise CliError("skill_unavailable", str(exc)) from exc
            sys.stdout.buffer.write(markdown.encode("utf-8"))
            sys.stdout.buffer.flush()
            return 0
        if not args.command:
            raise CliError("invalid_arguments", "Use --help for the command syntax.")
        if args.command == "remote-mcp" and args.action == "setup":
            repo_root = Path(__file__).resolve().parents[1]
            src_root = str(repo_root / "src")
            if not sys.path or sys.path[0] != src_root:
                sys.path.insert(0, src_root)
            from teamupd import remote_mcp_setup
            forwarded_argv = ["--port", str(args.port), "--lang", str(args.lang)]
            if args.public_url:
                forwarded_argv.extend(["--public-url", str(args.public_url)])
            if args.data_dir:
                forwarded_argv.extend(["--data-dir", str(args.data_dir)])
            if args.dry_run:
                forwarded_argv.append("--dry-run")
            if args.json:
                forwarded_argv.append("--json")
            return int(remote_mcp_setup.main(forwarded_argv))
        if args.command == "worker-protocol":
            result = load_worker_protocol_spec()
            payload = json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n"
            buffer = getattr(sys.stdout, "buffer", None)
            if buffer is not None:
                buffer.write(payload.encode("utf-8"))
                buffer.flush()
            else:
                sys.stdout.write(payload)
            return 0
        wb = Workbench()
        result = run(args, wb)
    except HelpRequested as exc:
        result = {"ok": True, "help": str(exc)}
    except CliError as exc:
        result = {"ok": False, "code": exc.code, "error": exc.error, **exc.details}
    except KeyboardInterrupt:
        result = {"ok": False, "code": "interrupted", "error": "已中断", "interrupted": True}
    except (KeyError, TypeError, ValueError, RecursionError):
        result = {"ok": False, "code": "workbench_data_invalid", "error": "Invalid workbench data."}
    payload = json.dumps(result, ensure_ascii=False, allow_nan=False)
    if wb is not None:
        payload = payload.replace(wb.token, "[redacted]")
    sys.stdout.buffer.write(payload.encode("utf-8") + b"\n")
    if result.get("ok") is True:
        return 0
    if result.get("interrupted") is True:
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
