"""Bootstrap one isolated Windows Kimi Work pilot from its protected install."""
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
from threading import Timer
import traceback
import zipfile

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / "src"))

from trisession import cli
from trisession.adapters import build_registry
from trisession.antigravity_bridge import PLUGIN as ANTIGRAVITY_PLUGIN, write_plugin
from trisession.admin_auth import call_admin_pipe, get_current_windows_token_identity, sign_operation_grant
from trisession.attempt_worktree import _git, _git_binary
from trisession.core import Service
from trisession.intent_signing import verify_receipt
from trisession.kimiwork_bridge import plugin_manifest
from trisession.kimiwork_intents import receipt_bytes
from trisession.worktree_acl import WindowsWorktreeAcl

HOST_VERSION = "3.2.29.38"
SESSION_SHA = "8d4c0d19b0a113aa2909af15c5d107392890afcbed86391ad2d4de9942ce6f8c"
KIMI_CODE_VERSION = "1.5.1"
KIMI_CODE_SESSION_SHA = "81c76e964ac646ab7e79f5a27fbd14b094e99e79693a23d8bf72b641830f851c"


ANTIGRAVITY_VERSION = "2.35.2.0"
ANTIGRAVITY_SESSION_SHA = "bf3974950cd0e084f71a815165d5d4f95d40d9e656fb7f73a227cdc558d58aa5"
ANTIGRAVITY_TITLE = "\u6d4b\u8bd5\u4f1a\u8bdd"


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def target(path):
    value = read(path)
    if isinstance(value, dict) and value.get("hostVersion") == KIMI_CODE_VERSION:
        expected = {"sessionId", "workspace", "account", "hostVersion", "profile"}
        if (set(value) != expected or not all(isinstance(v, str) and v for v in value.values())
                or sha256(value["sessionId"].encode("utf-8")).hexdigest() != KIMI_CODE_SESSION_SHA
                or value["account"] != "local-desktop" or not Path(value["workspace"]).is_absolute()):
            raise ValueError("Original Kimi Code session metadata did not match the verified target")
        profile = Path(value["profile"]).resolve(strict=True)
        if profile != (Path.home() / ".kimi-code").resolve(strict=True):
            raise ValueError("Kimi Code profile is not the current interactive user")
        with (profile / "session_index.jsonl").open(encoding="utf-8") as index:
            session, = [row for line in index if (row := json.loads(line)).get("sessionId") == value["sessionId"]
                        and not row.get("deleted")]
        folder = (profile / session["sessionDir"]).resolve(strict=True)
        if not folder.is_relative_to(profile / "sessions") or Path(session["workDir"]) != Path(value["workspace"]):
            raise ValueError("Kimi Code session index changed")
        native = read(folder / "state.json")
        if (native["id"] != value["sessionId"] or native["title"] != "\u4f60\u662f\u8c01" or native.get("archived")
                or Path(native["cwd"]) != Path(value["workspace"])):
            raise ValueError("Kimi Code native metadata changed")
        return value
    if isinstance(value, dict) and value.get("hostVersion") == ANTIGRAVITY_VERSION:
        if (set(value) != {"sessionId", "workspace", "account", "hostVersion"}
                or not isinstance(value["sessionId"], str) or value["workspace"] != ""
                or value["account"] != "local-desktop"
                or sha256(value["sessionId"].encode()).hexdigest() != ANTIGRAVITY_SESSION_SHA):
            raise ValueError("Antigravity session metadata did not match the verified target")
        profile = Path.home() / ".gemini/antigravity"
        uri = (profile / "conversation_summaries.db").resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute("SELECT conversation_id,workspace_uris,status,not_fully_idle,killed "
                              "FROM conversation_summaries WHERE title=?", (ANTIGRAVITY_TITLE,)).fetchall()
        if (len(rows) != 1 or rows[0][0] != value["sessionId"] or json.loads(rows[0][1] or "[]") != []
                or rows[0][2:] != ("CASCADE_RUN_STATUS_IDLE", 0, 0)):
            raise ValueError("Antigravity old session must remain uniquely identified and idle")
        return value
    fields = ("sessionId", "workspace", "account", "hostVersion")
    if (not isinstance(value, dict) or set(value) != set(fields)
            or any(not isinstance(value[field], str) or not value[field].strip() for field in fields)
            or sha256(value["sessionId"].encode("utf-8")).hexdigest() != SESSION_SHA
            or not Path(value["workspace"]).is_absolute()
            or value["hostVersion"] != HOST_VERSION):
        raise ValueError("Original Kimi Work session metadata did not match the verified target")
    return value


def pilot_market(tag, short="kw"):
    return f"teamup-{short}-r9-{tag}"


def pilot_identity(version):
    if version == ANTIGRAVITY_VERSION:
        return "antigravity", "ag", "Antigravity", "antigravity-desktop"
    if version == KIMI_CODE_VERSION:
        return "kimicode", "kc", "Kimi Code", "kimi-code-desktop"
    if version != HOST_VERSION:
        raise ValueError("Unsupported pinned Kimi desktop version")
    return "kimiwork", "kw", "Kimi Work", "kimi-work-desktop"


def prepare(root, public, metadata, tag, service_sid, desktop_sid, desktop_session, key, public_key):
    info = target(metadata)
    host, short, label, native = pilot_identity(info["hostVersion"])
    state, config = root / "state", root / "private"
    pipes = f"teamup-r9-{short}-{tag}"
    descriptor = {"deployment_id": f"r9-{short}-{tag}", "coordinator_pipe": r"\\.\pipe" + "\\" + pipes,
                  "service_sid": service_sid, "service_sid_mode": "token_user", "pipe_io_timeout_sec": 5.0}
    secret = secrets.token_hex(32)
    deployment = {
        **descriptor, "ledger_instance_id": f"LEDGER-R9-{short.upper()}-{tag}", "state_root": str(state),
        "protected_config_root": str(config), "protected_config_owner_sids": ["S-1-5-32-544"],
        "allowed_admin_sids": ["S-1-5-18"], "allowed_mcp_client_sids": [desktop_sid],
        "dsh_medium_client_sid": desktop_sid, "dsh_windows_session_id": int(desktop_session),
        "approval_client_sid": desktop_sid, "approval_desktop_mode": "same_desktop_high",
        "trusted_issuers": {short + "-pilot": {"allowed_roles": ["codex"], "key_material": secret,
                                         "fingerprint_sha256": sha256(secret.encode()).hexdigest()}},
        "attempt_worktree": {name: str(root / folder) for name, folder in
                            (("main_repo", "worktree-main"), ("staging_repo", "staging.git"),
                             ("worktree_parent", "attempts"))},
        host + "_manual": {"key_name": key, "public_key_hex": public_key, "connection_id": f"{short}-{tag}",
                            "connection_proof": secrets.token_hex(32)},
    }
    if host == "kimicode":
        deployment[host + "_manual"].update(session_sha256=KIMI_CODE_SESSION_SHA, host_version=KIMI_CODE_VERSION)
    elif host == "antigravity":
        deployment[host + "_manual"].update(session_sha256=ANTIGRAVITY_SESSION_SHA, host_version=ANTIGRAVITY_VERSION)
    proof = state / "proofs.sqlite3"
    proof.touch(exist_ok=False)
    write(config / "mcp" / (host + ".json"), {
        "endpointId": host, "hostType": host, "sessionKey": host,
        "sessionId": info["sessionId"], "host": native, "account": info["account"],
        "workspace": str(public) if host == "antigravity" else info["workspace"], "allowedClientSids": [desktop_sid],
        "roots": [str(root / "attempts")], "proofDb": str(proof),
    })
    write(config / "deployment.json", deployment)
    write(public / "coordinator-client.json", descriptor)
    client = public / "client"
    if host == "antigravity":
        plugin_dir = public / "pilot-plugin" / ANTIGRAVITY_PLUGIN
        plugin_dir.parent.mkdir()
        write_plugin(plugin_dir, client, client / "runtime/python.exe", pipes, service_sid)
        with zipfile.ZipFile(public / "teamup-ag-r9.zip", "x", zipfile.ZIP_DEFLATED) as plugin:
            for file in sorted(plugin_dir.iterdir()):
                plugin.write(file, str(file.relative_to(plugin_dir.parent)))
        return
    manifest = plugin_manifest(client, client / "runtime/python.exe", pipes, service_sid,
                               market=pilot_market(tag) if host == "kimiwork" else None, host=host)
    plugin_dir = public / "pilot-plugin"
    plugin_dir.mkdir()
    write(plugin_dir / "kimi.plugin.json", manifest)
    with zipfile.ZipFile(public / f"teamup-{short}-r9.zip", "x", zipfile.ZIP_DEFLATED) as plugin:
        plugin.write(plugin_dir / "kimi.plugin.json", "kimi.plugin.json")
    if host == "kimicode":
        write(public / "marketplace.json", {"version": "2", "plugins": [{
            "id": manifest["name"], "displayName": f"Team up · {label} 试点", "source": "./pilot-plugin",
            "clients": ["desktop"], "platforms": ["windows"],
        }]})


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "XDG_CONFIG_HOME"))}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(
        [_git_binary(), "-c", f"safe.directory={repo}", "-c", "core.hooksPath=NUL",
         "-c", "core.fsmonitor=false", "-c", "commit.gpgSign=false", *args],
        cwd=repo, env=env, text=True, encoding="utf-8", timeout=30, capture_output=True,
    )
    if result.returncode:
        raise RuntimeError(f"Pilot Git exited {result.returncode}: {result.stderr.strip()[-2048:]}")
    return result.stdout.strip()


def seed_staging(main, staging, bundle, base):
    # Local fetch starts Git's MSYS shell, which cannot start on the private service desktop.
    git(main, "bundle", "create", str(bundle), "HEAD")
    git(staging, "init", "--bare", "--quiet", "--template=")
    git(staging, "bundle", "unbundle", str(bundle))
    git(staging, "update-ref", "refs/heads/pilot-base", base)
    bundle.unlink()


def serve(root, tag, host_version):
    host, short, label, _ = pilot_identity(host_version)
    os.environ.pop("TRISESSION_ALLOW_REAL_DELIVERY", None)
    state, config = root / "state", root / "private"
    dep = read(config / "deployment.json")
    token = get_current_windows_token_identity()
    if (not token.identity_complete or token.user_sid != dep["service_sid"]
            or token.elevated or token.is_admin or token.integrity_level != "Medium" or token.ui_access is not False):
        raise PermissionError("Pilot service token is unverified")
    main, staging = root / "worktree-main", root / "staging.git"
    git(main, "init", "--quiet", "--template=")
    (main / "README.txt").write_text(f"{label} isolated pilot\n", encoding="utf-8")
    git(main, "add", "--", "README.txt")
    git(main, "-c", "user.name=Team up pilot", "-c", "user.email=teamup-pilot@localhost",
        "commit", "--quiet", "-m", "Isolated pilot base")
    base = git(main, "rev-parse", "HEAD")
    seed_staging(main, staging, state / "pilot-base.bundle", base)
    endpoint = read(config / "mcp" / (host + ".json"))
    service = Service(state, build_registry(state, config, mode="native"),
                      source="real", coordinator_service=True)
    if service.store.rows("tasks"):
        raise RuntimeError("Pilot requires a fresh ledger")
    from trisession.kimiwork_coordinator import KimiWorkCoordinator

    service._kimiwork_runtime = KimiWorkCoordinator(service, service._load_deployment()[0])

    def grant(action, task=""):
        service.set_operation_grant(sign_operation_grant(
            secret=dep["trusted_issuers"][short + "-pilot"]["key_material"], issuer_id=short + "-pilot",
            role="codex", action=action, ledger_id=dep["ledger_instance_id"],
            deployment_id=dep["deployment_id"], control_generation=1,
            binding_generation=str((service.binding("codex") or {}).get("generation", 0)), task_id=task,
        ))

    grant("bind")
    service.bind(role="codex", harness="codex", host="local-coordinator", session_id=f"{short}-pilot-{tag}",
                 account="isolated-pilot", workspace=str(root), host_version="R9", transport="self")
    grant("bind")
    binding = service.bind(
        role=host, harness=host, host=endpoint["host"], session_id=endpoint["sessionId"],
        account=endpoint["account"], workspace=endpoint["workspace"], host_version=host_version,
        transport="mcp-claim", verified=True, evidence={
            "method": "pinned-original-session-pretooluse", "host": endpoint["host"],
            "session_id": endpoint["sessionId"], "host_version": host_version,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        },
    )["binding"]
    if str(binding["verified"]) != "1":
        raise RuntimeError("Pilot target binding was not verified")
    grant("create_task")
    task = service.create_task(title=f"{label} 单端试点", plan=[
        {"participant": "codex", "harness": "codex", "session": "codex", "write_scope": "scope:merge"},
        {"participant": host, "harness": host, "session": host, "write_scope": "scope:branch"},
    ])["task"]["task_id"]
    grant("dispatch", task)
    reserved = service.dispatch(task_id=task, roles=[host],
                                isolated_retry={"expected_attempt": 0, "base": base, "manual_wake": True})
    if not reserved["ok"] or service.attempt(task, host, 1)["state"] != "manual_awaiting_claim":
        raise RuntimeError("Sealed manual worktree was not reserved")
    payload = f"TEAMUP_R9_{host.upper()}_{tag}"
    write(root / "diagnostics/ready.json", {"taskId": task, "base": base, "payload": payload,
                                           "market": pilot_market(tag, short),
                                          "sha256": sha256(payload.encode("ascii")).hexdigest(),
                                          "publicKey": dep[host + "_manual"]["public_key_hex"]})
    return cli.main(["--source", "real", "--mode", "native", "--config-dir", str(config),
                     "--state-dir", str(state), "coordinator-serve", "--pipe-name", dep["coordinator_pipe"]])


def stop(root, *, role="kimiwork"):
    dep = read(root / "private/deployment.json")
    ready = read(root / "diagnostics/ready.json")
    uri = (root / "state/real/hub.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        attempt = db.execute("SELECT * FROM attempts WHERE task_id=? AND role=? AND attempt_no='1'",
                             (ready["taskId"], role)).fetchone()
        if attempt is None:
            raise RuntimeError("Pilot attempt missing")
        workspace = Path(attempt["target_workspace"])
        if workspace.parent != root / "attempts":
            raise PermissionError("Pilot workspace outside the isolated worktree root")
        frozen = (int(attempt["target_workspace_dev"]), int(attempt["target_workspace_ino"]))
        acl = WindowsWorktreeAcl(dep["service_sid"], dep["approval_client_sid"])
        if attempt["state"] in ("manual_awaiting_claim", "handed_back"):
            acl.verify(workspace, writable=False, expected_root=frozen)
        else:
            acl.seal(workspace, require_no_write_handles=True, expected_root=frozen)
            acl.verify(workspace, writable=False, expected_root=frozen)
        meta = json.loads(attempt["worktree_json"])
        commit = meta.get("commit")
        if attempt["state"] == "handed_back":
            staging = root / "staging.git"
            if (_git(staging, "rev-parse", meta["branch"]).decode("ascii").strip() != commit
                    or sha256(_git(staging, "show", f"{commit}:pilot-proof.txt")).hexdigest() != ready["sha256"]):
                raise RuntimeError("Handback commit or pilot artifact does not match")
        write(root / "diagnostics/close.json", {"taskId": ready["taskId"], "state": attempt["state"],
                                              "commit": commit, "writeAccessRevoked": True})


def verify(public, close, envelope):
    ready = read(public / "pilot-ready.json")
    closed = read(close)
    message = read(envelope)
    receipt = message["receipt"]
    if (ready["taskId"] != closed["taskId"]
            or closed["state"] != "handed_back" or closed["writeAccessRevoked"] is not True
            or receipt.get("task_id") != ready["taskId"]
            or receipt.get("attempt_id") != 1 or receipt.get("binding_epoch") != 1
            or receipt.get("session_digest") != SESSION_SHA or receipt.get("endpoint") != "kimiwork"
            or receipt.get("tool_name") != "trisession_submit_result"
            or receipt.get("decision") != "executed" or receipt.get("commit_sha") != closed["commit"]
            or not verify_receipt(ready["publicKey"], receipt_bytes(receipt), message["signature"])):
        raise ValueError("Handback receipt does not match the sealed pilot result")
    print(json.dumps({"ok": True, "taskId": ready["taskId"], "commit": closed["commit"]}))


def code_pilot_evidence(root, host="kimicode"):
    session_sha = ANTIGRAVITY_SESSION_SHA if host == "antigravity" else KIMI_CODE_SESSION_SHA
    ready = read(root / "diagnostics/ready.json")
    task = ready["taskId"]
    signed = []
    path = root / "state" / (host + "-intents.sqlite")
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            signed = [json.loads(r[0]) for r in db.execute("SELECT terminal FROM kwi_intent "
                                   "WHERE endpoint=? AND state='executed' AND attempt=1", (host,))]
    with closing(sqlite3.connect((root / "state/real/hub.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        attempt, = db.execute("SELECT * FROM attempts WHERE task_id=? AND role=?", (task, host)).fetchall()
        business = db.execute("SELECT kind,receipt_id,content_sha256 FROM receipts WHERE task_id=? AND role=? "
                              "AND attempt_no='1' AND state='accepted' AND kind IN ('claim','handback')", (task, host)).fetchall()
    counts = {kind: sum(row["kind"] == kind for row in business) for kind in ("claim", "handback")}
    report = {"taskId": task, "state": attempt["state"], "attempt": int(attempt["attempt_no"]),
              "receiptCounts": counts, "signedTools": []}
    if not signed:
        return report, attempt
    with closing(sqlite3.connect((root / "state/proofs.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        used = db.execute("SELECT tool_name,approval_request_id,approval_receipt_id,args_sha,host_call_id,conv_digest,"
                          "binding_generation,approval_mode FROM proofs WHERE task_id=? AND used=1 AND attempt_no=1", (task,)).fetchall()
    report["humanApprovalsUsed"] = len(used)
    for envelope in signed:
        receipt = envelope["receipt"]
        if (receipt["task_id"] != task or receipt["endpoint"] != host or receipt["attempt_id"] != 1
                or receipt["binding_epoch"] != int(attempt["binding_generation"])
                or receipt["session_digest"] != session_sha or receipt["decision"] != "executed"
                or not verify_receipt(ready["publicKey"], receipt_bytes(receipt), envelope["signature"])):
            raise ValueError("Original Kimi Code signed receipt is invalid")
        tool = receipt["tool_name"]
        if tool in report["signedTools"]:
            raise ValueError("Multiple executed receipts for the same tool")
        if tool == "trisession_claim_task" and any(row["kind"] == "claim" and row["receipt_id"] == receipt["claim_receipt"]
                                                   for row in business):
            report["claimReceipt"] = receipt["claim_receipt"]
            business_id = receipt["claim_receipt"]
        elif (tool == "trisession_submit_result" and any(row["kind"] == "handback" and row["receipt_id"] == receipt["handback_receipt"]
                                                        and row["content_sha256"] == receipt["content_sha256"] for row in business)
              and json.loads(attempt["worktree_json"])["commit"] == receipt["commit_sha"]):
            report.update(handbackReceipt=receipt["handback_receipt"], commit=receipt["commit_sha"])
            business_id = receipt["handback_receipt"]
        else:
            raise ValueError("Original Kimi Code signed receipt does not match the accepted business receipt")
        authority = (tool, receipt["approval_request_id"], business_id, receipt["args_sha256"], receipt["tool_call_id"],
                     session_sha[:12], str(receipt["binding_epoch"]), "human_confirmed")
        if used.count(authority) != 1:
            raise ValueError("Original Kimi Code signed receipt is missing its consumed human approval")
        report["signedTools"].append(tool)
    return report, attempt


def observe_code(root, public, destination, host="kimicode"):
    report, _ = code_pilot_evidence(root, host)
    desc = read(public / "coordinator-client.json")
    try:
        pending = call_admin_pipe(desc["coordinator_pipe"], {"op": "approval_pending"}, timeout_sec=1,
                                  expected_server_sid=desc["service_sid"], require_server_identity=True)
    except (OSError, ValueError, RuntimeError):
        pending = {"ok": False}
    report["approvalReadback"] = pending.get("ok") is True
    items = [card for card in pending.get("requests", [])
             if report["approvalReadback"] and card["endpoint"] == host and card["taskId"] == report["taskId"]]
    report["approvalTools"] = [card["tool"] for card in items]
    write(destination, report)


def export_code(root, destination, host="kimicode"):
    report, attempt = code_pilot_evidence(root, host)
    closed = read(root / "diagnostics/close.json")
    report["writeAccessRevoked"] = closed["writeAccessRevoked"]
    if closed["state"] == "handed_back" and report.get("commit") == closed["commit"]:
        report["artifactSha256"] = read(root / "diagnostics/ready.json")["sha256"]
        (destination.parent / "revocation-target.txt").write_text(
            str(Path(attempt["target_workspace"]) / "pilot-proof.txt"), encoding="utf-8")
    write(destination, report)


if __name__ == "__main__":
    mode, *args = sys.argv[1:]
    if mode == "prepare":
        prepare(*(Path(value) for value in args[:3]), *args[3:])
    elif mode == "target":
        target(Path(args[0]))
    elif mode == "ready":
        desc = read(Path(args[0]) / "coordinator-client.json")
        result = call_admin_pipe(desc["coordinator_pipe"], {"op": "approval_pending"}, timeout_sec=3,
                                 expected_server_sid=desc["service_sid"], require_server_identity=True)
        if result != {"ok": True, "requests": []}:
            raise SystemExit("Unexpected response from the pilot approval pipe")
    elif mode == "serve":
        root = Path(args[0])
        with (root / "diagnostics/coordinator.log").open("x", encoding="utf-8") as output:
            with redirect_stdout(output), redirect_stderr(output):
                watchdog = Timer(30 * 60, lambda: os._exit(124))
                watchdog.daemon = True
                watchdog.start()
                try:
                    raise SystemExit(serve(root, *args[1:]))
                except Exception:
                    traceback.print_exc()
                    raise
                finally:
                    watchdog.cancel()
    elif mode == "stop":
        stop(Path(args[0]), role=args[1] if len(args) > 1 else "kimiwork")
    elif mode == "verify":
        verify(*(Path(value) for value in args))
    elif mode == "observe-code":
        observe_code(*(Path(value) for value in args[:3]), *args[3:])
    elif mode == "export-code":
        export_code(*(Path(value) for value in args[:2]), *args[2:])
    else:
        raise SystemExit("Unknown pilot mode")
