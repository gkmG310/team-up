"""Create isolated four- and six-branch ledgers, bindings, endpoints and auth fixtures."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

CAND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CAND / "src"))

from trisession.adapters import build_registry  # noqa: E402
from trisession.core import Service  # noqa: E402

WORKSPACE = "pilot-workspace"
ACCOUNT = "synthetic-account"
HOST_VERSION = "0.2.2-rc.5"
ARTIFACT_TEXT = "unified-mcp synthetic artifact\n"
BINDINGS = {
    "codex": ("host-codex", "sess-codex", "codex", "self"),
    "dsh": ("host-dsh", "sess-dsh-A", "dsh", "synthetic"),
    "kimicode": ("host-kimi-code", "sess-kimi-code-A", "kimicode", "synthetic"),
    "kimiwork": ("host-kimi-work", "sess-kimi-work-A", "kimiwork", "synthetic"),
    "opencode": ("host-opencode", "sess-opencode-A", "opencode", "synthetic"),
    "zcode": ("host-zcode", "sess-zcode-A", "zcode", "synthetic"),
    "antigravity": ("host-antigravity", "sess-antigravity-A", "antigravity", "synthetic"),
}
EXTERNAL = ["dsh", "kimicode", "kimiwork", "opencode", "zcode"]


def iso(delta_hours: float = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=delta_hours)).isoformat(timespec="milliseconds")


def binding_payload(role: str, host: str, session: str, harness: str, transport: str,
                    *, verified: bool = True, valid_until: str = "", workspace: str = WORKSPACE) -> dict:
    return {
        "role": role, "host": host, "session_id": session, "harness": harness,
        "transport": transport, "account": ACCOUNT, "workspace": workspace,
        "host_version": HOST_VERSION,
        "evidence": {"method": "synthetic-host-code", "checked_at": iso(),
                     "host_version": HOST_VERSION, "host": host, "session_id": session},
        "verified": verified, "valid_until": valid_until or iso(24),
        "title": f"synthetic {role}",
    }


def endpoint_payload(endpoint_id: str, session_key: str, host: str, session: str,
                     work: Path) -> dict:
    return {"endpointId": endpoint_id, "sessionKey": session_key, "host": host,
            "sessionId": session, "workspace": WORKSPACE, "roots": [str(work)]}


def write_endpoint(config: Path, data: dict) -> None:
    path = config / "mcp" / f"{data['endpointId']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def plan_for(roles: list[str]) -> list[dict]:
    out = []
    for role in roles:
        harness = BINDINGS[role][2] if role in BINDINGS else role
        out.append({"participant": role, "harness": harness, "session": role,
                    "task_role": "publish" if role == "codex" else "branch",
                    "write_scope": "scope:merge" if role == "codex" else "scope:branch"})
    return out


def confirm_attempt_stop(service: Service, task_id: str, role: str, attempt_no: int = 1) -> dict:
    branch = service.branch(task_id, role)
    session_key = str(branch.get("session_key") or role)
    harness = str(branch.get("harness") or role)
    if service.adapters.transport(harness) == "synthetic":
        service.adapters.synthetic(session_key).mark_stopped(task_id, attempt_no)
    return service.stop_confirm(
        task_id=task_id,
        role=role,
        attempt_no=attempt_no,
        evidence=f"synthetic-stop:{task_id}/{role}/a{attempt_no}",
        children_stopped=True,
        children_evidence="synthetic-child-stopped",
        actor="codex",
    )


def complete_codex(service: Service, task: str, artifact: Path, evidence_file: Path,
                   evidence_sha: str) -> dict:
    dispatch = service.dispatch(task_id=task, roles=["codex"])
    if not dispatch.get("outcomes") or not dispatch["outcomes"][0].get("ok"):
        raise RuntimeError(f"codex dispatch failed: {dispatch}")
    handback = service.handback(
        task_id=task, role="codex", attempt_no=1, handback_state="final",
        summary="codex publish branch", assertions=[{"name": "publish", "passed": True}],
        evidence=[{"path": str(evidence_file), "sha256": evidence_sha}],
        artifacts=[{"id": "codex.md", "name": "codex.md", "path": str(artifact),
                    "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest().upper()}],
        run_no=1, authorized_roots=[str(artifact.parent.parent)], actor="codex")
    rid = handback["receipt"]["receipt_id"]
    service.review(task_id=task, role="codex", decision="accept", attempt_no=1,
                   handback_id=rid, note="synthetic codex branch", actor="codex")
    confirm_attempt_stop(service, task, "codex", 1)
    return {"handback": rid}


def main() -> int:
    work = Path(sys.argv[1]).resolve()
    if work.exists() and (not work.is_dir() or any(work.iterdir())):
        raise SystemExit("setup requires an empty working directory")
    state = work / "state"
    config = work / "config"
    artifacts = work / "artifacts"
    evidence = work / "evidence"
    for path in (state, config, artifacts, evidence):
        path.mkdir(parents=True, exist_ok=True)
    (config / "mcp").mkdir(parents=True, exist_ok=True)
    service = Service(state, build_registry(state, config, mode="synthetic"), source="synthetic")

    legacy_roles = ("codex", *EXTERNAL)
    for role in legacy_roles:
        host, session, harness, transport = BINDINGS[role]
        service.bind(**binding_payload(role, host, session, harness, transport))

    artifact_sha = {}
    for role in legacy_roles:
        path = artifacts / f"{role}.md"
        path.write_text(ARTIFACT_TEXT + role + "\n", encoding="utf-8")
        artifact_sha[role] = hashlib.sha256(path.read_bytes()).hexdigest().upper()
    evidence_file = evidence / "host-entry.json"
    evidence_file.write_text(json.dumps({"synthetic": True}), encoding="utf-8")
    evidence_sha = hashlib.sha256(evidence_file.read_bytes()).hexdigest().upper()

    four = service.create_task(title="unified MCP four branches", scope="synthetic-four",
                               plan=plan_for(["codex", "dsh", "kimicode", "kimiwork"]),
                               allow_multiple=True)
    four_task = four["task"]["task_id"]
    complete_codex(service, four_task, artifacts / "codex.md", evidence_file, evidence_sha)

    six = service.create_task(title="unified MCP six branches", scope="synthetic-six",
                              plan=plan_for(["codex", *EXTERNAL]), allow_multiple=True)
    six_task = six["task"]["task_id"]
    complete_codex(service, six_task, artifacts / "codex.md", evidence_file, evidence_sha)

    endpoints = {}
    for endpoint in EXTERNAL:
        host, session, _harness, _transport = BINDINGS[endpoint]
        data = endpoint_payload(endpoint, endpoint, host, session, work)
        endpoints[endpoint] = data
        write_endpoint(config, data)

    # Original six auth cases: unverified, expired, wrong binding, non-target,
    # revoked, missing identity.
    auth_roles = ["auth_unverified", "auth_expired", "auth_wrong", "auth_nontarget",
                  "auth_revoked", "auth_missing"]
    auth = service.create_task(title="unified MCP auth denials", scope="synthetic-auth",
                               plan=plan_for(auth_roles), allow_multiple=True)
    auth_task = auth["task"]["task_id"]
    for role in auth_roles:
        service.bind(**binding_payload(role, f"host-{role}", f"sess-{role}", role, "synthetic"))
    service.bind(**binding_payload("auth_unverified", "host-auth_unverified",
                                   "sess-auth_unverified", "auth_unverified", "synthetic",
                                   verified=False))
    service.bind(**binding_payload("auth_expired", "host-auth_expired",
                                   "sess-auth_expired", "auth_expired", "synthetic",
                                   verified=True, valid_until=iso(-1)))
    service.revoke_binding(role="auth_revoked", reason="synthetic revoked binding")
    write_endpoint(config, endpoint_payload("auth_unverified", "auth_unverified",
                                            "host-auth_unverified", "sess-auth_unverified", work))
    write_endpoint(config, endpoint_payload("auth_expired", "auth_expired",
                                            "host-auth_expired", "sess-auth_expired", work))
    write_endpoint(config, endpoint_payload("auth_revoked", "auth_revoked",
                                            "host-auth_revoked", "sess-auth_revoked", work))
    # wrong binding: endpoint points at a host different from its binding.
    write_endpoint(config, endpoint_payload("auth_wrong", "auth_wrong",
                                            "host-wrong", "sess-auth_wrong", work))
    # non-target: valid dsh endpoint on a task without a dsh branch.
    write_endpoint(config, endpoint_payload("auth_nontarget", "dsh", "host-dsh",
                                            "sess-dsh-A", work))
    # auth_missing intentionally has no endpoint file.

    # New endpoint write-isolation cases: missing identity, non-target, unverified.
    new_auth_roles = ["auth_oc_missing", "auth_oc_nontarget", "auth_oc_unverified",
                      "auth_zc_missing", "auth_zc_nontarget", "auth_zc_unverified"]
    new_auth = service.create_task(title="unified MCP OpenCode/ZCode auth denials",
                                   scope="synthetic-auth-new",
                                   plan=plan_for(new_auth_roles), allow_multiple=True)
    new_auth_task = new_auth["task"]["task_id"]
    for role in new_auth_roles:
        service.bind(**binding_payload(role, f"host-{role}", f"sess-{role}", role, "synthetic"))
    service.bind(**binding_payload("auth_oc_unverified", "host-auth_oc_unverified",
                                   "sess-auth_oc_unverified", "auth_oc_unverified",
                                   "synthetic", verified=False))
    service.bind(**binding_payload("auth_zc_unverified", "host-auth_zc_unverified",
                                   "sess-auth_zc_unverified", "auth_zc_unverified",
                                   "synthetic", verified=False))
    write_endpoint(config, endpoint_payload("auth_oc_unverified", "auth_oc_unverified",
                                            "host-auth_oc_unverified",
                                            "sess-auth_oc_unverified", work))
    write_endpoint(config, endpoint_payload("auth_zc_unverified", "auth_zc_unverified",
                                            "host-auth_zc_unverified",
                                            "sess-auth_zc_unverified", work))
    write_endpoint(config, endpoint_payload("auth_oc_nontarget", "opencode",
                                            "host-opencode", "sess-opencode-A", work))
    write_endpoint(config, endpoint_payload("auth_zc_nontarget", "zcode",
                                            "host-zcode", "sess-zcode-A", work))
    # auth_oc_missing and auth_zc_missing intentionally have no files.

    cross_oc = service.create_task(title="cross target for OpenCode denial",
                                   scope="synthetic-cross",
                                   plan=plan_for(["zcode"]), allow_multiple=True)
    cross_zc = service.create_task(title="cross target for ZCode denial",
                                   scope="synthetic-cross",
                                   plan=plan_for(["opencode"]), allow_multiple=True)

    service.bind(**binding_payload("dsh_paused", "host-dsh-paused", "sess-dsh-paused",
                                   "dsh", "synthetic", workspace=f"{WORKSPACE}-paused"))
    paused_plan = [
        {"participant": "codex", "harness": "codex", "session": "codex",
         "task_role": "publish", "write_scope": "scope:merge"},
        {"participant": "dsh", "harness": "dsh", "session": "dsh_paused",
         "task_role": "branch", "write_scope": "scope:branch"},
    ]
    paused = service.create_task(title="unified MCP paused board", scope="synthetic-paused",
                                 plan=paused_plan, allow_multiple=True)
    paused_task = paused["task"]["task_id"]
    paused_dispatch = service.dispatch(task_id=paused_task, roles=["dsh"])
    if not paused_dispatch.get("outcomes") or not paused_dispatch["outcomes"][0].get("ok"):
        raise RuntimeError(f"paused dispatch failed: {paused_dispatch}")
    service._pause_for_stop(paused_task, "dsh", 1, "synthetic stop uncertainty")

    case = {
        "work": str(work), "state": str(state), "config": str(config),
        "python": sys.executable, "impl": str(CAND),
        "artifacts": str(artifacts), "evidence": str(evidence_file),
        "task": four_task, "taskSix": six_task, "authTask": auth_task,
        "newAuthTask": new_auth_task,
        "crossOpenTask": cross_oc["task"]["task_id"],
        "crossZcodeTask": cross_zc["task"]["task_id"],
        "pausedTask": paused_task,
        "artifactSha": artifact_sha, "evidenceSha": evidence_sha,
        "endpoints": endpoints,
        "targets": {role: BINDINGS[role][1] for role in legacy_roles},
        "external": EXTERNAL,
        "authEndpoints": {role: role for role in auth_roles},
        "newAuthRoles": new_auth_roles,
    }
    (work / "case.json").write_text(json.dumps(case, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    print(json.dumps(case, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
