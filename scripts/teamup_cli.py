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
import stat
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
    roles = ["codex", "antigravity", "kimicode", "kimiwork", "dsh", "opencode", "zcode"]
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
            "participants": {"type": "array", "minItems": 1, "maxItems": 7, "items": {
                "type": "object", "additionalProperties": False, "required": ["role", "paths", "summary"],
                "properties": {"role": {"enum": roles},
                               "paths": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 131}},
                               "summary": {"type": "string", "minLength": 1, "maxLength": 1200}}}},
            "cards": {"type": "array", "minItems": 1, "maxItems": 16, "items": {
                "type": "object", "additionalProperties": False,
                "required": ["cardId", "title", "eligibleRoles", "paths", "summary"],
                "properties": {
                    "cardId": {"type": "string", "pattern": "^[a-z0-9][a-z0-9._-]{1,47}$"},
                    "title": {"type": "string", "minLength": 1, "maxLength": 160},
                    "eligibleRoles": {"type": "array", "minItems": 1, "maxItems": 6, "uniqueItems": True,
                                      "items": {"enum": [role for role in roles if role != "kimiwork"]}},
                    "paths": {"type": "array", "minItems": 1, "maxItems": 8,
                              "items": {"type": "string", "maxLength": 131}},
                    "summary": {"type": "string", "minLength": 1, "maxLength": 1200},
                    "maxAttempts": {"type": "integer", "minimum": 1, "maximum": 3, "default": 3},
                },
            }},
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
        "各卡写域不得重叠，每卡最多 3 轮。--dry-run 预览，正式提交需要一次桌面起跑审批。\n"
        "modelOverrides、effortOverrides、executionModes 为可选角色映射，仅可设置相应参与端支持的值。\n"
        "JSON Schema\n" + json.dumps(schema, ensure_ascii=False, indent=2)
        + "\n最小双端示例\n" + json.dumps(example, ensure_ascii=False, indent=2)
    )


def parser():
    root = Parser(prog="teamup")
    cmd = root.add_subparsers(dest="command", required=True)
    cmd.add_parser("status")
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
    models = cmd.add_parser("models").add_subparsers(dest="action", required=True)
    models.add_parser("list").add_argument("--role")
    edit = models.add_parser("set")
    edit.add_argument("--role", required=True)
    edit.add_argument("--model")
    edit.add_argument("--effort")
    edit.add_argument("--mode", choices=["cli", "desktop"])
    dispatch = cmd.add_parser("dispatch", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=dispatch_help())
    dispatch.add_argument("--project", required=True)
    dispatch.add_argument("--lead", choices=["codex", "antigravity"], default="codex")
    dispatch.add_argument("--approval-mode", choices=["auto", "strict", "default", "turbo"])
    dispatch.add_argument("--idempotency-key")
    dispatch.add_argument("--dry-run", action="store_true")
    source = dispatch.add_mutually_exclusive_group(required=True)
    source.add_argument("--spec-file")
    source.add_argument("--prompt")
    source.add_argument("--prompt-file")
    tasks = cmd.add_parser("task").add_subparsers(dest="action", required=True)
    ls = tasks.add_parser("list")
    ls.add_argument("--project")
    ls.add_argument("--archived", action="store_true")
    tasks.add_parser("status").add_argument("--task")
    for action in ("rename", "archive", "unarchive", "say", "cancel", "accept"):
        task = tasks.add_parser(action)
        task.add_argument("--task", required=True)
        if action == "rename":
            task.add_argument("--title", required=True)
        elif action == "say":
            task.add_argument("--message", required=True)
        elif action == "cancel":
            task.add_argument("--reason", default="", help="可选终止原因，最多 240 字")
    retry = tasks.add_parser("retry-failed", help="从已结束批次读取失败卡草案")
    retry.add_argument("--task", required=True)
    retry.add_argument("--out", help="将 spec 写入尚不存在的 JSON 文件")
    retry.add_argument("--dry-run", action="store_true", help="同时执行只读派工预检")
    wait = cmd.add_parser(
        "wait", description="只读等待任务状态变化，适合在后台运行。命中即输出一行 JSON 并退出。",
        epilog=("在 Agent 的后台命令工具中运行，或在 PowerShell 使用："
                'Start-Job { & "$env:LOCALAPPDATA\\TeamUp\\teamup.cmd" wait '
                "--task start-0123456789abcdef0123456789abcdef --until approved --timeout 600 }"),
    )
    wait.add_argument("--task", required=True, help="起跑申请 start-* 或看板任务 TASK-*")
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
    export = cmd.add_parser("export", description="将已验收任务的固定提交导出为增量 Git bundle（压缩后最大 2 MiB）。目标文件须尚不存在。",
                            epilog="总量超限可用 --role 分端导出。单端超限返回 project_export_too_large。"
                                   "在已有审批基线的业务仓库运行 git bundle verify <bundle>，再按返回的 refs 执行 git fetch <bundle> <ref>。")
    export.add_argument("--task", required=True, help="看板 TASK-短号或原生任务 ID")
    selection = export.add_mutually_exclusive_group()
    selection.add_argument("--role", help="仅导出指定端，省略则导出全部已验收写入端")
    selection.add_argument("--card", help="仅导出已签终验且通过的指定批次工单")
    export.add_argument("--out", required=True, help="本机 Git bundle 输出路径")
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
    return root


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


class Workbench:
    def __init__(self):
        try:
            session = Path(os.environ["LOCALAPPDATA"]) / "TeamUp" / "cli-session.json"
            if not session.is_absolute():
                raise ValueError
            for part in (session, *session.parents):
                info = part.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ValueError
            data = json_object(read_file(session, 4096))
            port, token = data.get("port"), data.get("token")
            if (data.get("schema") != "teamup.cli_session.v1" or type(port) is not int or not 1 <= port <= 65535
                    or not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token)):
                raise ValueError
        except (OSError, KeyError, ValueError, CliError):
            raise CliError("cli_session_unavailable", "Start the Team Up workbench first.") from None
        self.port = port
        self.token = token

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

    def call(self, path, *, data=None, query=None, timeout=None, idempotency_key=None):
        method = "GET" if data is None else "POST"
        uri = path + ("?" + urlencode(query) if query else "")
        deadline = None if timeout is None else time.monotonic() + timeout
        # A protected export can spend up to 120 seconds verifying sealed worktrees.
        if timeout is None:
            timeout = 135 if path == "/api/cli/export" and method == "GET" else 35
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{4,128}", idempotency_key)):
            raise CliError("invalid_idempotency_key")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        sent = False
        try:
            body = None if data is None else json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
            identity = self._prove_connection(conn, deadline)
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
                    "spec_unknown_top_level_field": "spec 顶层仅支持 title、goal、scope、participants、modelOverrides、effortOverrides、executionModes；详见 dispatch --help。",
                    "invalid_cli_participants": "participants 必须包含主控，各角色唯一，每条有 role、paths、summary。",
                    "invalid_exclusive_path": "participants[].paths 仅支持安全相对路径、目录前缀及末尾 / 或 /**。",
                    "external_write_paths_required": "外部项目至少有一名写入端的 participants[].paths 需要包含文件或目录。",
                    "cli_write_paths_overlap": "participants[].paths 中存在重复或包含关系。",
                }
                roles = {"codex", "antigravity", "kimicode", "kimiwork", "dsh", "opencode", "zcode"}
                choices = roles | {"auto", "strict", "default", "turbo"}
                details = {}
                for field, accepted in (("role", roles), ("field", {"modelOverrides", "effortOverrides"}),
                                        ("requested", choices), ("current", choices)):
                    value = parsed.get(field)
                    if field in parsed and (value is None or isinstance(value, str) and value in accepted):
                        details[field] = value
                missing = parsed.get("missingRoles")
                if isinstance(missing, list) and len(missing) <= len(roles) and all(
                        isinstance(role, str) and role in roles for role in missing):
                    details["missingRoles"] = missing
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
                raise CliError(code, hints.get(code), details)
            return parsed
        except (OSError, UnicodeError, http.client.HTTPException):
            code = "write_result_unknown" if method == "POST" and sent else "workbench_unavailable"
            raise CliError(code) from None
        finally:
            conn.close()

    def wait_for_event(self, project_id, cursor, deadline):
        # SSE is an advisory wake-up only. Ignore data and confirm via /api/cli/tasks.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=max(0.001, deadline - time.monotonic()))
        response = None
        try:
            identity = self._prove_connection(conn, deadline)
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
        except (OSError, http.client.HTTPException):
            return
        finally:
            if response is not None:
                response.close()
            conn.close()


def _current_final_record(task):
    approval = task.get("finalApproval")
    if isinstance(approval, dict):
        return {"kind": "accept", **{key: approval[key] for key in ("requestId", "state", "expiresAt")}}


WAIT_RECHECK_SECONDS = 4.0
_DRAFT_FAILURES = {"rejected", "expired", "stale"}


def wait_task(args, wb):
    if not 1 <= args.timeout <= 3600:
        raise CliError("invalid_wait_timeout", "timeout 须为 1 至 3600 秒")
    if not re.fullmatch(r"start-[0-9a-fA-F]{32}|TASK-[0-9A-F]{8}", args.task):
        raise CliError("invalid_wait_task")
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
            approved = bool(re.fullmatch(r"TASK-[0-9A-F]{8}", pref)) and (start == "committed" or args.task.startswith("TASK-"))
            collect_ready = task.get("collectReady") is True
            last_state = terminal or ("collect_ready" if collect_ready else start or ("committed" if approved else "unknown"))
            if args.until == "terminal" and terminal:
                return output(True, terminal)
            if terminal in _DRAFT_FAILURES:
                return output(False, terminal, code="draft_" + terminal)
            if args.until == "approved" and (approved or start == "queued"):
                return output(True, "queued" if start == "queued" else "approved")
            if terminal == "cancelled":
                return output(False, terminal, code="task_cancelled")
            if terminal == "failed":
                code = task.get("failureCode")
                if code not in ("all_cards_failed", "pool_partial_disallowed", "all_workers_blocked"):
                    code = "pool_failed"
                return output(False, terminal, code=code)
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
    return {
        "bindings": pools.get("bindings") or pools.get("roleBindings") or {},
        "quotaSummary": {
            pool_id: {"title": entry.get("title"), "status": entry.get("status"),
                      "windows": [{"name": row.get("name"), "remainingPercent": row.get("pct")}
                                  for row in entry.get("subPools", [])]}
            for pool_id, entry in (pools.get("pools") or {}).items()
        },
    }


def run(args, wb):
    if args.command == "wait":
        return wait_task(args, wb)
    if args.command == "status":
        card = wb.call("/api/ops/status").get("statusCard", {})
        pending = wb.call("/api/drafts/pending")
        hosts = card.get("hosts") or {}
        return {
            "ok": True, "deploymentId": card.get("deploymentId"), "servicesOk": card.get("servicesOk"),
            "approvalReady": card.get("approvalReady"), "approvalReadinessSource": card.get("approvalReadinessSource"),
            "approvalPolicy": card.get("approvalPolicy"), "controlRole": card.get("controlRole"),
            "cli": {**((card.get("cliHealth") or {}).get("roles") or {}),
                                           "kimiwork": hosts.get("kimiwork") if isinstance(hosts, dict) else None},
            "pendingDraftsCount": len(pending.get("drafts") or []),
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
        return wb.call("/api/projects", data=None if args.action == "list" else {
            "name": args.name, "workspace_path": args.workspace,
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
        key = args.idempotency_key
        if key is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", key):
            raise CliError("invalid_idempotency_key")
        key = key or uuid.uuid4().hex
        digest = hashlib.sha256(("teamup.cli:" + key).encode()).hexdigest()[:32]
        data = {"projectId": args.project, "leadRole": args.lead, "dryRun": args.dry_run,
                "requestId": "start-" + digest}
        if args.approval_mode:
            data["approvalMode"] = args.approval_mode
        if args.spec_file:
            data["spec"] = json_object(read_file(args.spec_file, 128 * 1024, size_error="spec_file_too_large_max_128_kib"))
        else:
            data["prompt"] = args.prompt if args.prompt is not None else read_file(
                args.prompt_file, 4 * 8000 + 3, size_error="prompt_too_long_max_8000")
            if len(data["prompt"].strip()) > 8000:
                raise CliError("prompt_too_long_max_8000")
        try:
            return {**wb.call("/api/cli/dispatch", data=data), "idempotencyKey": key}
        except CliError as exc:
            return {"ok": False, "code": exc.code, "error": exc.error, "requestId": data["requestId"],
                    "idempotencyKey": key, **exc.details}
    if args.command == "task":
        if args.action == "list":
            query = {"list": "1", "archived": "1" if args.archived else "0"}
            if args.project:
                query["project_id"] = args.project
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
        if args.action == "cancel":
            if not re.fullmatch(r"start-[A-Fa-f0-9]{32}|TASK-[A-F0-9]{8}", args.task) or len(args.reason) > 240:
                raise CliError("bad_task_cancel")
            return wb.call("/api/tasks/" + quote(args.task, safe="") + "/manage",
                           data={"action": "cancel", "reason": args.reason})
        query = {"task": args.task} if args.task else {}
        lookup = wb.call("/api/cli/tasks", query=query)
        if args.action == "status":
            task = lookup["task"]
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
    if args.command == "diff":
        selector = {"card": args.card} if args.card is not None else {"role": args.role}
        result = wb.call("/api/diff", query={"task_ref": args.task, "mode": "readable", **selector})
        return {"ok": True, "text": "\n".join(file.get("unified", file.get("diff", ""))
                                                   for file in result.get("files", [])),
                "truncated": bool(result.get("truncated"))} if args.text else result
    return {"ok": True, **quota_summary(wb.call("/api/quota-pools/refresh", data={}))}


def main():
    wb = None
    try:
        args = parser().parse_args()
        wb = Workbench()
        result = run(args, wb)
    except HelpRequested as exc:
        result = {"ok": True, "help": str(exc)}
    except CliError as exc:
        result = {"ok": False, "code": exc.code, "error": exc.error, **exc.details}
    except (KeyError, TypeError, ValueError, RecursionError):
        result = {"ok": False, "code": "workbench_data_invalid", "error": "Invalid workbench data."}
    payload = json.dumps(result, ensure_ascii=False, allow_nan=False)
    if wb is not None:
        payload = payload.replace(wb.token, "[redacted]")
    sys.stdout.buffer.write(payload.encode("utf-8") + b"\n")
    return 0 if result.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
