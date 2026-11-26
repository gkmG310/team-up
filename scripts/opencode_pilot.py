"""Bootstrap the single authorized OpenCode 2.4.2 original-session pilot."""
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
from threading import Timer
import time
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parent))
from kimiwork_pilot import git, read, seed_staging, stop, write
from trisession.adapters import build_registry
from trisession.admin_auth import (
    AdminPipeServer, call_admin_pipe, get_current_windows_token_identity,
    grant_coordinator_identity_queries, sign_operation_grant,
)
from trisession.approval import register_connection
from trisession.core import Service
from trisession.opencode_pilot import idle_confirmed


VERSION = "2.4.2"
SESSION_SHA = "6471f57c758a6c893a7dc0477c3829dd112bff1b7710b7766cbb7ad8479f20d8"
ISSUER = "oc-pilot"
HOST = "opencode-desktop"


def target(path):
    doc = read(path)
    if (set(doc) != {"sessionId", "projectId", "workspace", "nativeDb", "hostVersion"}
            or any(not isinstance(value, str) or not value for value in doc.values())
            or sha256(doc["sessionId"].encode()).hexdigest() != SESSION_SHA
            or doc["hostVersion"] != VERSION
            or not Path(doc["workspace"]).is_dir()
            or not Path(doc["workspace"]).is_absolute()
            or not Path(doc["nativeDb"]).is_absolute()):
        raise ValueError("Original OpenCode metadata does not match the pilot")
    dbpath = Path(doc["nativeDb"]).resolve(strict=True)
    with closing(sqlite3.connect(dbpath.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            "SELECT project_id,directory,parent_id,time_archived FROM session_v2 "
            "WHERE id=? AND title=?", (doc["sessionId"], "\u80fd\u5426\u8fdb\u884c\u5bf9\u8bdd"),
        ).fetchall()
    if len(rows) != 1 or rows[0][0] != doc["projectId"] or Path(rows[0][1]) != Path(doc["workspace"]) or any(rows[0][2:]):
        raise ValueError("The target OpenCode session is gone, moved, archived or a child session")
    return doc


def prepare(root, public, metadata, tag, service_sid, desktop_sid, desktop_session):
    info = target(metadata)
    descriptor = {
        "deployment_id": "r9-oc-" + tag, "coordinator_pipe": r"\\.\pipe\teamup-r9-oc-" + tag,
        "service_sid": service_sid, "service_sid_mode": "token_user", "pipe_io_timeout_sec": 5.0,
    }
    secret = secrets.token_hex(32)
    config = root / "private"
    state = root / "state"
    connection = {"connectionId": "OC-" + secrets.token_hex(12), "connectionProof": secrets.token_hex(32)}
    policy = {name: str(root / child) for name, child in (
        ("main_repo", "worktree-main"), ("staging_repo", "staging.git"), ("worktree_parent", "attempts"),
    )}
    deployment = {
        **descriptor, "ledger_instance_id": "LEDGER-R9-OC-" + tag, "state_root": str(state),
        "protected_config_root": str(config), "protected_config_owner_sids": ["S-1-5-32-544"],
        "allowed_admin_sids": ["S-1-5-18"], "allowed_mcp_client_sids": [desktop_sid],
        "dsh_medium_client_sid": desktop_sid, "dsh_windows_session_id": int(desktop_session),
        "approval_client_sid": desktop_sid, "approval_desktop_mode": "same_desktop_high",
        "trusted_issuers": {ISSUER: {"allowed_roles": ["codex"], "key_material": secret,
                                      "fingerprint_sha256": sha256(secret.encode()).hexdigest()}},
        "attempt_worktree": policy,
        "opencode_pilot": {"session_sha256": SESSION_SHA, "host_version": VERSION},
    }
    proof = state / "proofs.sqlite3"
    proof.touch(exist_ok=False)
    write(config / "mcp/opencode.json", {
        "endpointId": "opencode", "hostType": "opencode", "sessionKey": "opencode", "host": HOST,
        "sessionId": info["sessionId"], "workspace": info["workspace"], "account": "local-desktop",
        "allowedClientSids": [desktop_sid], "roots": [policy["worktree_parent"]], "proofDb": str(proof),
    })
    write(config / "deployment.json", deployment)
    write(config / "opencode-enrollment.json", {
        "id": connection["connectionId"], "sha256": sha256(connection["connectionProof"].encode()).hexdigest(),
    })
    write(public / "coordinator-client.json", descriptor)
    write(public / "opencode-connection.json", connection)
    client = public / "client"
    write(public / "opencode-pilot.plugin.json", {"plugins": [{
        "package": str(client / "hosts/opencode/plugin"),
        "options": {
            "enabled": True, "source": "real", "hostVersion": VERSION,
            "targetSessionId": info["sessionId"], "targetProjectId": info["projectId"],
            "targetDirectory": info["workspace"], "pythonExe": str(client / "runtime/python.exe"),
            "stateDir": str(public), "configDir": str(public),
            "connectionFile": str(public / "opencode-connection.json"),
            "wake": {"enabled": True, "nativeDb": info["nativeDb"], "host": HOST, "account": "local-desktop"},
        },
    }]})


def serve(root, tag):
    os.environ["TRISESSION_ALLOW_REAL_DELIVERY"] = "1"
    state, config = root / "state", root / "private"
    dep = read(config / "deployment.json")
    caller = get_current_windows_token_identity()
    if (not caller.identity_complete or caller.user_sid != dep["service_sid"]
            or caller.elevated or caller.is_admin or caller.integrity_level != "Medium" or caller.ui_access is not False
            or dep["deployment_id"] != "r9-oc-" + tag):
        raise PermissionError("OpenCode coordinator identity unavailable")
    main, staging = root / "worktree-main", root / "staging.git"
    git(main, "init", "--quiet", "--template=")
    (main / "README.txt").write_text("OpenCode single-host pilot\n", encoding="utf-8")
    git(main, "add", "--", "README.txt")
    git(main, "-c", "user.name=Team up pilot", "-c", "user.email=teamup-pilot@localhost",
        "commit", "--quiet", "-m", "Isolated pilot base")
    base = git(main, "rev-parse", "HEAD")
    seed_staging(main, staging, state / "pilot-base.bundle", base)
    svc = Service(state, build_registry(state, config, mode="native"), source="real", coordinator_service=True)
    if svc.store.rows("tasks") or not svc._opencode_enabled():
        raise RuntimeError("OpenCode pilot requires a new protected ledger")
    endpoint = read(config / "mcp/opencode.json")

    def grant(action, task=""):
        svc.set_operation_grant(sign_operation_grant(
            secret=dep["trusted_issuers"][ISSUER]["key_material"], issuer_id=ISSUER, role="codex",
            action=action, ledger_id=dep["ledger_instance_id"], deployment_id=dep["deployment_id"],
            control_generation=1, binding_generation=str((svc.binding("codex") or {}).get("generation", 0)), task_id=task,
        ))

    grant("bind")
    svc.bind(role="codex", harness="codex", host="local-coordinator", session_id="oc-pilot-" + tag,
             account="isolated-pilot", workspace=str(root), host_version="R9", transport="self")
    grant("bind")
    binding = svc.bind(
        role="opencode", harness="opencode", host=HOST, session_id=endpoint["sessionId"],
        account=endpoint["account"], workspace=endpoint["workspace"], host_version=VERSION,
        transport="mcp-claim", verified=True, evidence={
            "method": "pinned-desktop-db-and-native-plugin", "host": HOST, "session_id": endpoint["sessionId"],
            "host_version": VERSION, "checked_at": datetime.now(timezone.utc).isoformat(),
        },
    )["binding"]
    if binding["verified"] != "1":
        raise RuntimeError("Pilot target binding was not verified")
    server, _, _, _ = svc._load_coordinator_mcp_tool(
        "list_mcp_tasks", {"op": "list_mcp_tasks", "endpoint_id": "opencode", "tool_args": {}},
        caller, approval_setup=True,
    )
    enrolled = read(config / "opencode-enrollment.json")
    if not register_connection(server, connection_id=enrolled["id"], credential_sha=enrolled["sha256"]).get("ok"):
        raise RuntimeError("OpenCode approval enrollment failed")
    payload = "TEAMUP_R9_OPENCODE_" + tag
    digest = sha256(payload.encode("ascii")).hexdigest()
    notes = (
        "只处理本次 Team up 单端验收。对给出的任务只调用一次 trisession_claim_task。"
        "等待当前桌面人工批准，成功后只在返回的 workspace 内用 OpenCode 原生工具写 pilot-proof.txt。"
        f"文件内容为 {payload}，UTF-8、无 BOM、无末尾换行，实算 SHA-256 应为 {digest}。"
        "只调用一次 trisession_submit_result，沿用领取回执和 runNo=1。"
        "artifacts 和 evidence 各放一项相同的实际绝对路径和 SHA-256，"
        "assertions 放一项 name=pilot-proof-sha256、passed=true，填简短 summary。"
        "等待交回批准。任何报错或结果未知时停止并返回状态，不要重新领单或提交。"
    )
    grant("create_task")
    task = svc.create_task(title="OpenCode 原会话真机试点", scope=notes, plan=[
        {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
        {"participant": "opencode", "harness": "opencode", "session": "opencode", "write_scope": "scope:branch"},
    ])["task"]["task_id"]
    svc.set_operation_grant(None)
    desk = dep["dsh_medium_client_sid"]
    grant_coordinator_identity_queries([desk])
    pipe = AdminPipeServer(dep["coordinator_pipe"], svc.handle_coordinator_pipe_request,
                           allowed_sids=["S-1-5-18", desk], owner_sid=dep["service_sid"],
                           io_timeout_sec=dep["pipe_io_timeout_sec"])
    pipe.start()
    try:
        write(root / "diagnostics/ready.json", {"taskId": task, "base": base, "payload": payload, "sha256": digest})
        deadline = time.monotonic() + 22 * 60
        sent = False
        while pipe._thread and pipe._thread.is_alive() and time.monotonic() < deadline:
            if not sent:
                with svc.store.lock(), svc.op_lock:
                    if idle_confirmed(svc, binding):
                        grant("dispatch", task)
                        try:
                            outcome = svc.dispatch(task_id=task, roles=["opencode"],
                                                   isolated_retry={"expected_attempt": 0, "base": base})
                        finally:
                            svc.set_operation_grant(None)
                        if not outcome.get("ok"):
                            raise RuntimeError("OpenCode protected wake was not reserved")
                        sent = True
            time.sleep(0.3 if not sent else 1)
    finally:
        pipe.stop()


def ready(public):
    desc = read(public / "coordinator-client.json")
    result = call_admin_pipe(desc["coordinator_pipe"], {"op": "approval_pending"}, timeout_sec=3,
                             expected_server_sid=desc["service_sid"], require_server_identity=True)
    if result != {"ok": True, "requests": []}:
        raise RuntimeError("OpenCode High IL approval pipe unavailable")


def main():
    mode, *argv = sys.argv[1:]
    if mode == "target":
        target(Path(argv[0]))
    elif mode == "prepare":
        prepare(*(Path(p) for p in argv[:3]), *argv[3:])
    elif mode == "ready":
        ready(Path(argv[0]))
    elif mode == "serve":
        root = Path(argv[0])
        with (root / "diagnostics/coordinator.log").open("x", encoding="utf-8") as log:
            with redirect_stdout(log), redirect_stderr(log):
                timer = Timer(25 * 60, lambda: os._exit(124))
                timer.daemon = True
                timer.start()
                try:
                    serve(root, argv[1])
                except Exception:
                    traceback.print_exc()
                    raise
                finally:
                    timer.cancel()
    elif mode == "stop":
        root = Path(argv[0])
        task = read(root / "diagnostics/ready.json")["taskId"]
        db = root / "state/real/hub.sqlite3"
        with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True)) as conn:
            created = conn.execute("SELECT 1 FROM attempts WHERE task_id=? AND role='opencode'", (task,)).fetchone()
        if created:
            stop(root, role="opencode")
        else:
            write(root / "diagnostics/close.json", {"taskId": task, "state": "no_wake"})
    else:
        raise ValueError("Unknown OpenCode pilot mode")


if __name__ == "__main__":
    main()
