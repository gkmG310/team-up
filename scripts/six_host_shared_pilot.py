"""Prepare identities for a single isolated six-host test deployment.

This module does not provision accounts, start services, or contact host sessions.
Its output must be published only into a verified protected deployment directory.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import copy
import argparse
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import sys
import tarfile
import time
import zipfile
from contextlib import closing
from datetime import datetime, timezone

_INSTALL = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path[:0] = [str(_INSTALL), str(_INSTALL / "src")]

from trisession.admin_auth import SIX_DEPLOYMENT_RE, allowed_protected_data_roots, is_allowed_protected_data_root

_SID = re.compile(r"S-1-5-21(?:-[0-9]+){4}\Z")
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_KEY = re.compile(r"[0-9a-f]{128}\Z")
_VERSIONS = {"kimiwork": "3.2.29.38", "kimicode": "1.5.1", "antigravity": "2.35.2.0"}
_DSH_SESSION_SHA = "aaf9ba4a902cff45270f6b423e3739896a8f221b8ec34f7e66b81a2fd324cf02"
_CODEX_SESSION_SHA = "f5ff10ec0964ce9450a7d27de76478ff7c78e732b705c0670705ef1506cf4836"
_CODEX_EVIDENCE_SHA = "5fd18c287e360882a40d7ffb4c7a28a56bc97f526ea356d04271dd89222eaa87"
_DSH_METADATA_SHA = "6c4061b686199921354c912c4ec8f3b1f72ff53046acda8fd341fd8053754558"
_KIMIWORK_METADATA_SHA = "53776b6e5c385ad53404b7146f1c1a2d6193a30075d15dbc5c6e2e67151f29c7"
_CODEX_METADATA_SHA = "e3e09857cee3ab70f7bbd0ac4739384856d9d8f9c66a851e68b7e0b5be0d7885"
_KIMICODE_METADATA_SHA = "db2fd04020b870f56076de4db62da4873783cc026c37658b4070b16a001882ca"
_OPENCODE_METADATA_SHA = "6012c9d256c0c46e0f4349a397725ddb68aa54a5e384abffae3ac9001f041ec9"
_ANTIGRAVITY_METADATA_SHA = "2fbaa6893d9bfd41a3b42cf215cc93d6fd9076f116f84348c25997f29bef2062"
_PROGRAM_DATA = Path("C:/ProgramData")
_SHARED_ROOT_RE = re.compile(r"TeamUpR9Six(Test|Prod)-([a-f0-9]{8})")
_SHARED_PREP_RE = re.compile(r"TeamUpR9Six(Test|Prod)Prep-([a-f0-9]{8})")
# The authorized desktop workspace is fixed independently of the service user's profile.
_CODEX_WORKSPACE = Path("C:/Users/Administrator/Documents/SampleApp")


def make_test_plan() -> list[dict[str, str]]:
    """One coordinator and five uniquely identified execution branches."""
    roles = ("codex", "dsh", "kimiwork", "kimicode", "opencode", "antigravity")
    return [{"participant": role, "harness": role, "session": role,
             "write_scope": "scope:merge" if role == "codex" else "scope:branch"} for role in roles]


def codex_acceptor_digest(session_id: str) -> str:
    """Bind the independent signer to the pinned Codex desktop session."""
    from trisession.core import canonical_identity, digest
    if (not isinstance(session_id, str)
            or hashlib.sha256(session_id.encode("utf-8")).hexdigest() != _CODEX_SESSION_SHA):
        raise ValueError("Codex session does not match the pinned target")
    host, session = canonical_identity("codex-desktop", session_id)
    return digest({"host": host, "session_id": session})


def make_codex_final_challenge(shared: dict, *, task_id: str, evidence_sha256: str, ready_at: float) -> dict:
    """Create a fresh task-bound challenge; caller must protect and persist it."""
    from trisession.admin_auth import canonical_json
    make_coordinator_descriptor(shared)
    now = time.time()
    if (shared.get("ledger_instance_id") != "LEDGER-SIX-TEST-" + shared["deployment_id"].rsplit("-", 1)[-1]
            or not isinstance(task_id, str) or not re.fullmatch(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", task_id)
            or not isinstance(evidence_sha256, str) or not _HEX.fullmatch(evidence_sha256)
            or type(ready_at) not in (int, float) or not math.isfinite(ready_at)
            or not now - 300 <= ready_at <= now):
        raise ValueError("fresh task-bound final evidence is required")
    nonce = secrets.token_hex(16)
    payload = {"deployment_id": shared["deployment_id"], "ledger_id": shared["ledger_instance_id"],
               "task_id": task_id, "evidence_sha256": evidence_sha256, "nonce": nonce}
    challenge = "TEAMUP-SIX-FINAL-" + hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()[:32]
    return {**payload, "ready_at": float(ready_at), "challenge": challenge,
            "session_sha256": _CODEX_SESSION_SHA}


def extract_codex_hook_probe(pin: dict, event: dict) -> dict:
    """Normalize one hook callback, stamping receipt time in the trusted caller.

    The protected caller must authenticate its pipe and pin, and separately
    establish desktop provenance; a Medium callback is not a signature.
    """
    if (not isinstance(pin, dict) or pin.get("session_sha256") != _CODEX_SESSION_SHA
            or not isinstance(pin.get("challenge"), str)
            or not re.fullmatch(r"TEAMUP-SIX-FINAL-[a-f0-9]{32}", pin["challenge"])
            or not isinstance(event, dict) or event.get("hook_event_name") != "PreToolUse"
            or event.get("tool_name") != "mcp__r9cdxprobe__r9_cdx_id"
            or event.get("tool_input") != {"challenge": pin["challenge"]}):
        raise ValueError("Codex hook does not match the pinned challenge and tool")
    session, turn, call = (event.get(key) for key in ("session_id", "turn_id", "tool_use_id"))
    if (any(not isinstance(value, str) or not 0 < len(value) <= 256 for value in (session, turn, call))
            or hashlib.sha256(session.encode("utf-8")).hexdigest() != _CODEX_SESSION_SHA):
        raise ValueError("Codex hook session, turn or call is unverified")
    return {"session_sha256": _CODEX_SESSION_SHA,
            "turn_sha256": hashlib.sha256(turn.encode("utf-8")).hexdigest(),
            "call_sha256": hashlib.sha256(call.encode("utf-8")).hexdigest(),
            "tool_name": event["tool_name"], "challenge_sha256": hashlib.sha256(pin["challenge"].encode()).hexdigest(),
            "observed_at": time.time(), "hook_event": "PreToolUse"}


def extract_codex_desktop_probe(pin: dict, *, session_id: str, turn_id: str, item: dict) -> dict:
    """Extract only probe metadata from one trusted, untruncated MCP tool item.

    The caller must independently pin the running probe implementation and
    prove the current challenge was loaded. This function does neither.
    """
    marker = "TEAMUP_CODEX_ID_PROBE_OK"
    if (not isinstance(pin, dict) or pin.get("session_sha256") != _CODEX_SESSION_SHA
            or not isinstance(pin.get("challenge"), str)
            or not re.fullmatch(r"TEAMUP-SIX-FINAL-[a-f0-9]{32}", pin["challenge"])
            or not isinstance(session_id, str) or not 0 < len(session_id) <= 256
            or hashlib.sha256(session_id.encode("utf-8")).hexdigest() != _CODEX_SESSION_SHA
            or not isinstance(turn_id, str) or not 0 < len(turn_id) <= 256 or not isinstance(item, dict)
            or item.get("type") != "mcpToolCall" or item.get("server") != "r9cdxprobe"
            or item.get("tool") != "r9_cdx_id" or item.get("arguments") != {"challenge": pin.get("challenge")}
            or item.get("status") != "completed" or item.get("error") is not None
            or not isinstance(item.get("id"), str) or not 0 < len(item["id"]) <= 256):
        raise ValueError("Codex desktop probe item does not match the pinned call")
    result = item.get("result")
    if (not isinstance(result, dict) or set(result) - {"content", "structuredContent", "_meta", "isError"}
            or result.get("content") != [{"type": "text", "text": marker}]
            or result.get("structuredContent") is not None or result.get("_meta") is not None
            or ("isError" in result and result["isError"] is not False)):
        raise ValueError("Codex desktop probe result is absent, truncated, or unsuccessful")
    return {"session_sha256": _CODEX_SESSION_SHA,
            "turn_sha256": hashlib.sha256(turn_id.encode("utf-8")).hexdigest(),
            "call_sha256": hashlib.sha256(item["id"].encode("utf-8")).hexdigest(),
            "tool_name": "mcp__r9cdxprobe__r9_cdx_id",
            "challenge_sha256": hashlib.sha256(pin["challenge"].encode("utf-8")).hexdigest(),
            "observed_at": time.time(), "status": "completed", "error": None,
            "result_is_error": result.get("isError"), "result_sha256": hashlib.sha256(marker.encode()).hexdigest()}


def validate_codex_final_pin(pin: dict, *, now: float | None = None) -> str:
    """Validate a fresh challenge's task, ledger, session and evidence binding."""
    from trisession.admin_auth import canonical_json
    keys = {"deployment_id", "ledger_id", "task_id", "evidence_sha256", "nonce", "ready_at", "challenge", "session_sha256"}
    if not isinstance(pin, dict) or set(pin) != keys:
        raise ValueError("Codex challenge pin is incomplete")
    match = re.fullmatch(r"DEP-SIX-TEST-([a-f0-9]{8})", str(pin["deployment_id"]))
    now = time.time() if now is None else now
    if (not match or pin["ledger_id"] != "LEDGER-SIX-TEST-" + match.group(1)
            or not isinstance(pin["task_id"], str) or not re.fullmatch(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", pin["task_id"])
            or not isinstance(pin["evidence_sha256"], str) or not _HEX.fullmatch(pin["evidence_sha256"])
            or not isinstance(pin["nonce"], str) or not re.fullmatch(r"[a-f0-9]{32}", pin["nonce"])
            or pin["session_sha256"] != _CODEX_SESSION_SHA
            or type(now) not in (int, float) or not math.isfinite(now)
            or type(pin["ready_at"]) not in (int, float) or not math.isfinite(pin["ready_at"])
            or not now - 300 <= pin["ready_at"] <= now):
        raise ValueError("Codex challenge pin scope or freshness is invalid")
    payload = {key: pin[key] for key in ("deployment_id", "ledger_id", "task_id", "evidence_sha256", "nonce")}
    expected = "TEAMUP-SIX-FINAL-" + hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()[:32]
    if pin["challenge"] != expected:
        raise ValueError("Codex challenge is not bound to current task evidence")
    return expected


def compare_codex_final_observations(pin: dict, hook: dict, desktop: dict) -> dict:
    """Compare metadata only; caller must obtain both inputs from protected independent sources.

    This comparison cannot establish input provenance, consume a challenge, or
    resist a malicious process under the same Windows account. The protected
    caller must persist and atomically consume the pin once. Do not use
    self-reported booleans.
    """
    pin_keys = {"deployment_id", "ledger_id", "task_id", "evidence_sha256", "nonce", "ready_at", "challenge", "session_sha256"}
    shared_keys = {"session_sha256", "turn_sha256", "call_sha256", "tool_name", "challenge_sha256", "observed_at"}
    if (not isinstance(pin, dict) or set(pin) != pin_keys or not isinstance(hook, dict)
            or set(hook) != shared_keys | {"hook_event"} or not isinstance(desktop, dict)
            or set(desktop) != shared_keys | {"status", "error", "result_is_error", "result_sha256"}):
        raise ValueError("Codex observation metadata is incomplete or contains unexpected fields")
    now = time.time()
    expected = validate_codex_final_pin(pin, now=now)
    for observed in (hook, desktop):
        if (observed["session_sha256"] != pin["session_sha256"]
                or not isinstance(observed["turn_sha256"], str) or not _HEX.fullmatch(observed["turn_sha256"])
                or not isinstance(observed["call_sha256"], str) or not _HEX.fullmatch(observed["call_sha256"])
                or not isinstance(observed["tool_name"], str)
                or observed["tool_name"] != "mcp__r9cdxprobe__r9_cdx_id"
                or observed["challenge_sha256"] != hashlib.sha256(expected.encode()).hexdigest()
                or type(observed["observed_at"]) not in (int, float) or not math.isfinite(observed["observed_at"])
                or type(pin["ready_at"]) not in (int, float) or not math.isfinite(pin["ready_at"])
                or not now - 300 <= pin["ready_at"] <= observed["observed_at"] <= now):
            raise ValueError("Codex observation scope or freshness is unverified")
    if (hook["hook_event"] != "PreToolUse" or desktop["status"] != "completed"
            or desktop["error"] is not None
            or (desktop["result_is_error"] is not None and desktop["result_is_error"] is not False)
            or desktop["result_sha256"] != hashlib.sha256(b"TEAMUP_CODEX_ID_PROBE_OK").hexdigest()
            or desktop["observed_at"] < hook["observed_at"]
            or any(hook[key] != desktop[key] for key in shared_keys - {"observed_at"})):
        raise ValueError("Codex hook and desktop observations do not match")
    return {"deployment_id": pin["deployment_id"], "ledger_id": pin["ledger_id"], "task_id": pin["task_id"],
            "evidence_sha256": pin["evidence_sha256"], "session_sha256": pin["session_sha256"],
            "turn_sha256": hook["turn_sha256"], "call_sha256": hook["call_sha256"],
            "challenge_sha256": hook["challenge_sha256"], "tool_name": hook["tool_name"]}


def load_pinned_targets(paths: dict, *, test_root: Path, codex_workspace: Path, codex_evidence: Path) -> dict:
    """Read the six authorized test targets without copying any old credentials.

    This checks pinned metadata and available host indexes; the launcher must
    separately verify live process/version and native delivery or hook evidence.
    """
    from scripts.kimiwork_pilot import target as kimi_target, SESSION_SHA as KIMIWORK_SESSION_SHA
    from scripts.opencode_pilot import target as opencode_target

    roles = {"codex", "dsh", "kimiwork", "kimicode", "opencode", "antigravity"}
    if not isinstance(paths, dict) or set(paths) != roles:
        raise ValueError("six pinned target files are required")
    test_root, codex_workspace = Path(test_root), Path(codex_workspace)
    if (not test_root.is_absolute() or ".." in test_root.parts
            or not is_allowed_protected_data_root(test_root.parent)
            or not _SHARED_ROOT_RE.fullmatch(test_root.name)
            or not codex_workspace.is_absolute() or codex_workspace.resolve() != _CODEX_WORKSPACE.resolve()):
        raise ValueError("test or Codex workspace differs from the pinned boundary")
    from trisession.admin_auth import read_path_security_info
    for path in (test_root.parent, codex_workspace):
        info = read_path_security_info(path)
        if not info["exists"] or not info["isDir"] or info["isReparse"] or info["reparseAncestors"]:
            raise ValueError("test or Codex workspace has an unsafe physical path")
    candidate = read_path_security_info(test_root)
    if candidate.get("exists") or candidate.get("lexists") or candidate.get("isReparse") or candidate.get("reparseAncestors"):
        raise ValueError("test root must be fresh and have no reparse ancestors")
    pinned = {}
    for role, expected in (("dsh", _DSH_METADATA_SHA), ("kimiwork", _KIMIWORK_METADATA_SHA),
                           ("codex", _CODEX_METADATA_SHA)):
        raw = Path(paths[role]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError("pinned metadata changed: " + role)
        pinned[role] = json.loads(raw.decode("utf-8-sig"))
    if hashlib.sha256(Path(codex_evidence).read_bytes()).hexdigest() != _CODEX_EVIDENCE_SHA:
        raise ValueError("Codex original-session evidence changed")
    other_pins = {"kimicode": _KIMICODE_METADATA_SHA, "opencode": _OPENCODE_METADATA_SHA,
                  "antigravity": _ANTIGRAVITY_METADATA_SHA}
    for role, expected in other_pins.items():
        if hashlib.sha256(Path(paths[role]).read_bytes()).hexdigest() != expected:
            raise ValueError("pinned metadata changed: " + role)
    work = pinned["kimiwork"]
    if (not isinstance(work, dict) or set(work) != {"sessionId", "workspace", "account", "hostVersion"}
            or any(not isinstance(value, str) or not value.strip() for value in work.values())
            or hashlib.sha256(work["sessionId"].encode()).hexdigest() != KIMIWORK_SESSION_SHA
            or not Path(work["workspace"]).is_absolute() or work["hostVersion"] != _VERSIONS["kimiwork"]):
        raise ValueError("pinned Kimi Work target differs")
    data = {role: kimi_target(Path(paths[role])) for role in ("kimicode", "antigravity")}
    data["kimiwork"] = work
    data["opencode"] = opencode_target(Path(paths["opencode"]))
    for role, expected in other_pins.items():
        if hashlib.sha256(Path(paths[role]).read_bytes()).hexdigest() != expected:
            raise ValueError("pinned metadata changed during verification: " + role)
    dsh = pinned["dsh"]
    codex = pinned["codex"]
    if (not isinstance(dsh, dict) or dsh.get("endpointId") != "dsh" or dsh.get("host") != "dsh-desktop"
            or not isinstance(dsh.get("sessionId"), str)
            or hashlib.sha256(dsh["sessionId"].encode()).hexdigest() != _DSH_SESSION_SHA
            or not isinstance(dsh.get("workspace"), str) or not Path(dsh["workspace"]).is_absolute()
            or not isinstance(dsh.get("account"), str) or not dsh["account"]):
        raise ValueError("pinned DSH target differs")
    if (not isinstance(codex, dict) or set(codex) != {"sessionId", "sessionSha", "cliVersion", "identityEvidenceSha"}
            or not isinstance(codex.get("sessionId"), str)
            or hashlib.sha256(codex["sessionId"].encode()).hexdigest() != _CODEX_SESSION_SHA
            or codex["sessionSha"] != _CODEX_SESSION_SHA or codex["identityEvidenceSha"] != _CODEX_EVIDENCE_SHA
            or codex["cliVersion"] != "0.171.0-alpha.13.2"):
        raise ValueError("pinned Codex target differs")
    targets = {"dsh": {"sessionId": dsh["sessionId"], "host": dsh["host"], "workspace": dsh["workspace"],
                       "account": dsh["account"], "hostVersion": "0.2.2-rc.5"},
               "codex": {"sessionId": codex["sessionId"], "host": "codex-desktop", "workspace": str(codex_workspace),
                         "account": "local-desktop", "hostVersion": codex["cliVersion"]}}
    for role, native in (("kimiwork", "kimi-work-desktop"), ("kimicode", "kimi-code-desktop"),
                         ("opencode", "opencode-desktop"), ("antigravity", "antigravity-desktop")):
        item = data[role]
        targets[role] = {"sessionId": item["sessionId"], "host": native,
                         "workspace": str(test_root / "public") if role == "antigravity" else item["workspace"],
                         "account": item.get("account", "local-desktop"), "hostVersion": item["hostVersion"]}
        if role == "opencode":
            targets[role].update(projectId=item["projectId"], nativeDb=item["nativeDb"])
    return targets


def shared_targets_digest(targets: dict) -> str:
    if not isinstance(targets, dict):
        raise ValueError("shared targets must be an object")
    encoded = json.dumps(targets, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def make_policy(root: Path, tag: str, *, service_sid: str, signer_sid: str,
                desktop_sid: str, desktop_session: int, codex_key: str,
                codex_session_digest: str, manual_hosts: dict, opencode_session_digest: str,
                targets_sha256: str, pilot_base: str = '', verifier_sid: str = '') -> dict:
    """Create one fresh shared policy; never read or reuse a single-host secret."""
    root = Path(root)
    root_profile = _SHARED_ROOT_RE.fullmatch(root.name)
    production = bool(root_profile and root_profile[1] == "Prod")
    kind = "PROD" if production else "TEST"
    if (not root.is_absolute() or ".." in root.parts or not re.fullmatch(r"[a-f0-9]{8}", tag)
            or production and root_profile[2] != tag
            or not all(isinstance(s, str) and _SID.fullmatch(s) for s in (service_sid, signer_sid, desktop_sid))
            or len({service_sid, signer_sid, desktop_sid}) != 3
            or type(desktop_session) is not int or desktop_session < 1
            or not isinstance(codex_key, str) or not _KEY.fullmatch(codex_key)
            or not isinstance(codex_session_digest, str) or not _HEX.fullmatch(codex_session_digest)
            or not isinstance(opencode_session_digest, str) or not _HEX.fullmatch(opencode_session_digest)
            or not isinstance(targets_sha256, str) or not _HEX.fullmatch(targets_sha256)
            or not isinstance(manual_hosts, dict) or set(manual_hosts) != set(_VERSIONS)
            or not isinstance(pilot_base, str)
            or (pilot_base and not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', pilot_base))):
        raise ValueError("shared pilot identities or root are invalid")
    if verifier_sid:
        if (not isinstance(verifier_sid, str) or not _SID.fullmatch(verifier_sid)
                or verifier_sid in {service_sid, signer_sid, desktop_sid}):
            raise ValueError("shared verifier identity must be valid and distinct")
    hosts = {}
    for host, version in _VERSIONS.items():
        info = manual_hosts[host]
        if (not isinstance(info, dict) or set(info) != {"public_key_hex", "session_sha256"}
                or not isinstance(info["public_key_hex"], str) or not _KEY.fullmatch(info["public_key_hex"])
                or not isinstance(info["session_sha256"], str) or not _HEX.fullmatch(info["session_sha256"])):
            raise ValueError("manual host identity is invalid")
        hosts[host] = {"key_name": f"teamup-{host}-receipt-{tag}", "public_key_hex": info["public_key_hex"],
                       "session_sha256": info["session_sha256"], "host_version": version,
                       "connection_id": f"{host}-{secrets.token_hex(12)}", "connection_proof": secrets.token_hex(32)}
    public_keys = [codex_key, *(item["public_key_hex"] for item in hosts.values())]
    sessions = [codex_session_digest, opencode_session_digest, *(item["session_sha256"] for item in hosts.values())]
    if len(set(public_keys)) != 4 or len(set(sessions)) != 5:
        raise ValueError("host keys and session identities must be distinct")
    fp = hashlib.sha256(bytes.fromhex(codex_key)).hexdigest()
    seed = secrets.token_hex(32)
    return {
        "deployment_id": f"DEP-SIX-{kind}-" + tag, "ledger_instance_id": f"LEDGER-SIX-{kind}-" + tag,
        "state_root": str(root / (f"six-{kind.lower()}-" + tag)), "protected_config_root": str(root / "private"),
        "protected_config_owner_sids": ["S-1-5-32-544"], "service_sid": service_sid,
        "service_sid_mode": "token_user", "acceptor_client_sid": signer_sid,
        **({"verifier_client_sid": verifier_sid} if verifier_sid else {}),
        "allowed_admin_sids": ["S-1-5-18"], "allowed_mcp_client_sids": [desktop_sid],
        "approval_client_sid": desktop_sid, "approval_desktop_mode": "same_desktop_high",
        "dsh_medium_client_sid": desktop_sid,
        **({"production_mode": True, "production_task_preauth": True, "dsh_session_sha256": _DSH_SESSION_SHA} if production
           else {"dsh_windows_session_id": desktop_session}),
        "coordinator_pipe": "\\\\.\\pipe\\teamup-r9-six-" + tag, "pipe_io_timeout_sec": 5,
        "shared_ledger_test": True, "shared_targets_sha256": targets_sha256,
        "opencode_pilot": {"session_sha256": opencode_session_digest, "host_version": "2.4.2"},
        "attempt_worktree": {"main_repo": str(root / "worktree-main"), "staging_repo": str(root / "staging.git"),
                             "worktree_parent": str(root / "attempts"),
                             **({'pilot_base': pilot_base} if pilot_base else {})},
        "trusted_issuers": {"shared-setup": {"allowed_roles": ["codex", "antigravity"] if production else ["codex"], "key_material": seed,
                                              "fingerprint_sha256": hashlib.sha256(seed.encode()).hexdigest()},
                            "codex-independent": {"allowed_roles": ["codex"], "acceptor_p256": codex_key,
                                                  "acceptor_session_sha256": codex_session_digest,
                                                  "fingerprint_sha256": fp}},
        "allowed_material_fingerprints": [fp],
        **{host + "_manual": value for host, value in hosts.items()},
    }


def make_bootstrap_policy(shared: dict, *, elevated_desktop_sid: str) -> dict:
    """Derive first-enrollment policy without changing ledger or key material.

    The caller must stop and verify the first coordinator before swapping policies.
    This function performs no publication and never starts a coordinator.
    """
    if (not isinstance(shared, dict) or shared.get("shared_ledger_test") is not True
            or not isinstance(elevated_desktop_sid, str) or not _SID.fullmatch(elevated_desktop_sid)
            or elevated_desktop_sid != shared.get("approval_client_sid")
            or elevated_desktop_sid in (shared.get("service_sid"), shared.get("acceptor_client_sid"))):
        raise ValueError("bootstrap identity is invalid")
    bootstrap = copy.deepcopy(shared)
    bootstrap["shared_ledger_test"] = False
    bootstrap.pop("production_task_preauth", None)
    bootstrap.pop("dsh_session_sha256", None)
    bootstrap.pop("verifier_client_sid", None)
    bootstrap["allowed_admin_sids"] = [elevated_desktop_sid]
    bootstrap["allowed_mcp_client_sids"] = []
    for field in ("approval_client_sid", "dsh_medium_client_sid", "dsh_windows_session_id",
                  "kimiwork_manual", "kimicode_manual", "antigravity_manual", "opencode_pilot"):
        bootstrap.pop(field, None)
    bootstrap["approval_desktop_mode"] = "separate_session"
    return bootstrap


def verify_policy_transition(bootstrap: dict, shared: dict, *, elevated_desktop_sid: str) -> None:
    """Reject any material or identity change between the two deployment stages."""
    if bootstrap != make_bootstrap_policy(shared, elevated_desktop_sid=elevated_desktop_sid):
        raise ValueError("bootstrap and shared deployment do not have the same frozen identity")


def make_phase_transition_records(bootstrap_bytes: bytes, shared_bytes: bytes, *, elevated_desktop_sid: str) -> tuple[dict, dict]:
    """Bind transition records to the actual staged bytes, without publishing them."""
    def decode(raw):
        if not isinstance(raw, bytes) or not 0 < len(raw) <= 1048576:
            raise ValueError('phase configuration bytes are invalid')
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError('duplicate phase configuration member')
                result[key] = value
            return result
        return json.loads(raw.decode('utf-8'), object_pairs_hook=unique)
    bootstrap, shared = decode(bootstrap_bytes), decode(shared_bytes)
    if not isinstance(bootstrap, dict) or not isinstance(shared, dict):
        raise ValueError('phase configurations must be objects')
    verify_policy_transition(bootstrap, shared, elevated_desktop_sid=elevated_desktop_sid)
    dep = shared.get('deployment_id')
    if not SIX_DEPLOYMENT_RE.fullmatch(str(dep)) or shared.get('ledger_instance_id') != dep.replace("DEP-", "LEDGER-", 1):
        raise ValueError('phase deployment and ledger are invalid')
    fields = {'deployment_id': dep, 'ledger_instance_id': shared['ledger_instance_id'],
              'bootstrap_sha256': hashlib.sha256(bootstrap_bytes).hexdigest(),
              'shared_sha256': hashlib.sha256(shared_bytes).hexdigest(), 'target_phase': 'shared'}
    return {'state': 'preparing', **fields}, {'state': 'committed', **fields}


def decide_phase_recovery(marker: dict, deployment_bytes: bytes, *, deployment_id: str,
                          ledger_instance_id: str, root_generation: int) -> str:
    """Classify an interrupted transition without changing disk or approving recovery."""
    expected = {'state', 'deployment_id', 'ledger_instance_id', 'bootstrap_sha256', 'shared_sha256', 'target_phase'}
    if (not isinstance(marker, dict) or set(marker) != expected or marker.get('state') != 'preparing'
            or not SIX_DEPLOYMENT_RE.fullmatch(str(deployment_id))
            or ledger_instance_id != deployment_id.replace("DEP-", "LEDGER-", 1)
            or marker.get('target_phase') != 'shared' or marker.get('deployment_id') != deployment_id
            or marker.get('ledger_instance_id') != ledger_instance_id
            or type(root_generation) is not int or root_generation != 1
            or not isinstance(deployment_bytes, bytes) or not 0 < len(deployment_bytes) <= 1048576
            or not all(isinstance(marker.get(k), str) and _HEX.fullmatch(marker[k])
                       for k in ('bootstrap_sha256', 'shared_sha256'))
            or marker['bootstrap_sha256'] == marker['shared_sha256']):
        raise ValueError('phase_transition_corrupted')
    current = hashlib.sha256(deployment_bytes).hexdigest()
    if current == marker['bootstrap_sha256']:
        return 'bootstrap_unchanged'
    if current == marker['shared_sha256']:
        return 'shared_written'
    raise ValueError('phase_transition_corrupted')


def _write_protected_phase_temp(path: Path, data: bytes, service_sid: str,
                                *, additional_read_sids: tuple[str, ...] = ()) -> None:
    """Create with protected owner/DACL and no sharing before writing any bytes."""
    import ctypes
    from ctypes import wintypes as wt
    from trisession.admin_auth import (_K32, _ADVAPI32, _SECURITY_ATTRIBUTES, INVALID_HANDLE_VALUE,
                                     GENERIC_READ, GENERIC_WRITE, _MODIFY_RIGHTS)
    from trisession.worktree_acl import _read_acl, _FileInformation
    readers = (service_sid, *additional_read_sids)
    if (os.name != 'nt' or any(not isinstance(s, str) or not _SID.fullmatch(s) for s in readers)
            or len(set(readers)) != len(readers) or not isinstance(data, bytes) or not data):
        raise ValueError('protected phase file input is invalid')
    descriptor = ctypes.c_void_p()
    sddl = 'O:BAD:P(A;;GA;;;SY)(A;;GA;;;BA)' + ''.join(f'(A;;GR;;;{sid})' for sid in readers)
    if not _ADVAPI32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    handle = None
    created = False
    complete = False
    try:
        attrs = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False)
        handle = _K32.CreateFileW(str(path), GENERIC_READ | GENERIC_WRITE, 0, ctypes.byref(attrs), 1,
                                  0x00200080, None)  # CREATE_NEW, OPEN_REPARSE_POINT, NORMAL
        if not handle or handle == INVALID_HANDLE_VALUE:
            raise ctypes.WinError(ctypes.get_last_error())
        created = True
        info = _FileInformation()
        if (not _K32.GetFileInformationByHandle(handle, ctypes.byref(info))
                or info.attributes & (0x400 | 0x10) or info.links != 1):
            raise PermissionError('phase temporary file identity is invalid')
        owner, protected, entries = _read_acl(handle)
        expected = {'S-1-5-18', 'S-1-5-32-544', *readers}
        rights_by_sid = {sid: rights for sid, rights, _ in entries}
        full_file_access, generic_all, file_generic_read = 0x1F01FF, 0x10000000, 0x120089
        if (owner != 'S-1-5-32-544' or not protected or len(entries) != len(expected)
                or {entry[0] for entry in entries} != expected
                or any(flags for _, _, flags in entries)
                or any(not (rights_by_sid.get(sid, 0) & generic_all
                            or rights_by_sid.get(sid, 0) & full_file_access == full_file_access)
                       for sid in ('S-1-5-18', 'S-1-5-32-544'))
                or any(not (rights_by_sid.get(sid, 0) & GENERIC_READ
                            or rights_by_sid.get(sid, 0) & file_generic_read == file_generic_read)
                       or rights_by_sid.get(sid, 0) & _MODIFY_RIGHTS for sid in readers)):
            raise PermissionError('phase temporary file ACL is invalid')
        buf = ctypes.create_string_buffer(data)
        written = wt.DWORD()
        if (not _K32.WriteFile(handle, buf, len(data), ctypes.byref(written), None)
                or written.value != len(data)):
            raise ctypes.WinError(ctypes.get_last_error())
        _K32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
        _K32.FlushFileBuffers.restype = wt.BOOL
        if not _K32.FlushFileBuffers(handle):
            raise ctypes.WinError(ctypes.get_last_error())
        complete = True
    finally:
        closing_failed = False
        if handle and handle != INVALID_HANDLE_VALUE:
            closing_failed = not bool(_K32.CloseHandle(handle))
        if descriptor.value:
            _K32.LocalFree(descriptor)
        if created and not complete and not closing_failed:
            path.unlink(missing_ok=True)
        if closing_failed and sys.exc_info()[0] is None:
            raise OSError('phase temporary file handle did not close')


def _stage_protected_phase_file(path: Path, data: bytes, service_sid: str) -> None:
    """Create once, or verify an identical protected staging file after interruption."""
    if os.path.lexists(path):
        if _read_protected_phase_file(path, service_sid) != data:
            raise ValueError('existing phase staging file differs')
        return
    temp = path.with_name(path.name + '.' + secrets.token_hex(16) + '.tmp')
    created = False
    try:
        _write_protected_phase_temp(temp, data, service_sid)
        created = True
        if _read_protected_phase_file(temp, service_sid) != data:
            raise PermissionError('staged phase file failed verification')
        # All legitimate staging holds the same lifecycle lock; never overwrite
        # another file even if an unexpected actor placed one meanwhile.
        if os.path.lexists(path):
            raise FileExistsError('phase staging destination already exists')
        os.rename(temp, path)
        created = False
        if _read_protected_phase_file(path, service_sid) != data:
            raise PermissionError('published phase staging file failed verification')
    finally:
        if created:
            temp.unlink(missing_ok=True)


def _transition_desktop_session(shared: dict) -> int:
    if shared.get("production_mode") is True:
        from trisession.admin_auth import active_console_session_id

        return active_console_session_id() or 0
    return shared["dsh_windows_session_id"]


def stage_phase_transition(bootstrap: dict, shared: dict, *, elevated_desktop_sid: str,
                           config_dir: Path, shared_input: Path) -> None:
    """Stage protected inputs after bootstrap exits, without publishing the phase."""
    from trisession.lifecycle import transition_lifecycle, verify_transition_state
    verify_policy_transition(bootstrap, shared, elevated_desktop_sid=elevated_desktop_sid)
    config_dir, shared_input = Path(config_dir), Path(shared_input)
    if (config_dir != Path(shared['protected_config_root'])
            or shared_input != config_dir / 'deployment.shared.input.json'):
        raise ValueError('invalid phase staging input location')
    sid = shared['service_sid']
    with transition_lifecycle(bootstrap, config_dir, desktop_sid=elevated_desktop_sid,
                              desktop_session=_transition_desktop_session(shared)):
        before = _read_protected_phase_file(config_dir / 'deployment.json', sid)
        after = _read_protected_phase_file(shared_input, sid)
        if _strict_phase_json(before) != bootstrap or _strict_phase_json(after) != shared:
            raise ValueError('phase staging inputs do not match frozen policy')
        preparing, committed = make_phase_transition_records(before, after, elevated_desktop_sid=elevated_desktop_sid)
        verify_transition_state(bootstrap, config_dir, expected_phase='bootstrap',
                                expected_config_sha256=preparing['bootstrap_sha256'])
        verify_enrolled_root(shared)
        encode = lambda value: json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('utf-8')
        for name, data in (('deployment.bootstrap.recovery.json', before),
                           ('deployment.shared.recovery.json', after),
                           ('deployment.shared.staged.json', after),
                           ('phase-transition.preparing.staged.json', encode(preparing)),
                           ('phase-transition.committed.staged.json', encode(committed))):
            _stage_protected_phase_file(config_dir / name, data, sid)


def switch_shared_policy(bootstrap: dict, shared: dict, *, elevated_desktop_sid: str,
                         config_dir: Path, staged_path: Path) -> None:
    """Publish staged transition files while holding the lifecycle and pipe locks.

    The caller must already have stopped and waited for its bootstrap child.
    Staged files are prepared by the elevated launcher and are never generated
    by a coordinator or desktop process.
    """
    from trisession.admin_auth import AdminPipeServer, load_deployment_config
    from trisession.lifecycle import LifecycleLockRetained, transition_lifecycle, verify_transition_state

    verify_policy_transition(bootstrap, shared, elevated_desktop_sid=elevated_desktop_sid)
    config_dir, staged_path = Path(config_dir), Path(staged_path)
    if config_dir != Path(shared['protected_config_root']) or staged_path != config_dir / 'deployment.shared.staged.json':
        raise ValueError('invalid shared policy staging path')
    active = config_dir / 'deployment.json'
    marker = config_dir / 'phase-transition.json'
    prepare_file = config_dir / 'phase-transition.preparing.staged.json'
    commit_file = config_dir / 'phase-transition.committed.staged.json'
    before_file = config_dir / 'deployment.bootstrap.recovery.json'
    after_file = config_dir / 'deployment.shared.recovery.json'
    with transition_lifecycle(bootstrap, config_dir, desktop_sid=elevated_desktop_sid,
                              desktop_session=_transition_desktop_session(shared)):
        before = _read_protected_phase_file(active, shared['service_sid'])
        after = _read_protected_phase_file(staged_path, shared['service_sid'])
        if (_read_protected_phase_file(before_file, shared['service_sid']) != before
                or _read_protected_phase_file(after_file, shared['service_sid']) != after):
            raise ValueError('phase recovery snapshots do not match staged policy bytes')
        preparing, committed = make_phase_transition_records(before, after, elevated_desktop_sid=elevated_desktop_sid)
        if _strict_phase_json(before) != bootstrap or _strict_phase_json(after) != shared:
            raise ValueError('phase policy does not match the frozen deployment')
        for path, phase in ((active, False), (staged_path, True)):
            loaded, _ = load_deployment_config(path)
            if (not loaded or loaded.get('shared_ledger_test') is not phase
                    or any(loaded.get(key) != shared[key] for key in ('deployment_id', 'ledger_instance_id', 'service_sid'))):
                raise ValueError('phase policy schema is invalid')
        verify_transition_state(bootstrap, config_dir, expected_phase='bootstrap',
                                expected_config_sha256=preparing['bootstrap_sha256'])
        if (_strict_phase_json(_read_protected_phase_file(prepare_file, shared['service_sid'])) != preparing
                or _strict_phase_json(_read_protected_phase_file(commit_file, shared['service_sid'])) != committed):
            raise ValueError('staged transition marker does not match policy bytes')
        verify_enrolled_root(shared)
        sentinel = AdminPipeServer(shared['coordinator_pipe'],
                                   lambda _request, _caller: {'ok': False, 'code': 'transition_in_progress'},
                                   allowed_sids=[elevated_desktop_sid], owner_sid='S-1-5-32-544')
        attempted = False
        try:
            sentinel.start()
            _require_transition_sentinel(sentinel)
            for path in (before_file, after_file, prepare_file, staged_path, commit_file):
                with path.open('r+b') as handle:
                    handle.flush()
                    os.fsync(handle.fileno())
            attempted = True
            os.replace(prepare_file, marker)
            if _strict_phase_json(_read_protected_phase_file(marker, shared['service_sid'])) != preparing:
                raise PermissionError('preparing marker could not be verified')
            os.replace(staged_path, active)
            if _read_protected_phase_file(active, shared['service_sid']) != after:
                raise PermissionError('shared policy could not be verified')
            _require_transition_sentinel(sentinel)
            os.replace(commit_file, marker)
            verify_transition_state(shared, config_dir, expected_phase='shared',
                                    expected_config_sha256=committed['shared_sha256'])
        except BaseException as exc:
            if attempted:
                raise LifecycleLockRetained('phase transition outcome requires explicit recovery') from exc
            raise
        finally:
            _stop_transition_sentinel(sentinel)


def _strict_phase_json(raw: bytes) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate phase JSON member')
            result[key] = value
        return result
    if not isinstance(raw, bytes) or not 0 < len(raw) <= 1048576:
        raise ValueError('invalid phase JSON size')
    value = json.loads(raw.decode('utf-8'), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError('phase JSON must be an object')
    return value


def _verify_protected_phase_file(path: Path, service_sid: str) -> None:
    from trisession.admin_auth import verify_protected_path, _path_access_is_protected, _MODIFY_RIGHTS
    admins = {'S-1-5-18', 'S-1-5-32-544'}
    if (not verify_protected_path(path, service_sid=service_sid, private=True, exact_trust=True)
            or not _path_access_is_protected(path, admins, _MODIFY_RIGHTS)):
        raise PermissionError('phase file ACL is not protected')


def _read_protected_phase_file(path: Path, service_sid: str) -> bytes:
    _verify_protected_phase_file(path, service_sid)
    with path.open('rb') as handle:
        raw = handle.read(1048577)
    if not 0 < len(raw) <= 1048576:
        raise ValueError('invalid protected phase file size')
    return raw


def _read_initial_phase_input(path: Path) -> bytes:
    """Read bounded bytes only after a service-independent path/ACL check."""
    import ctypes
    from ctypes import wintypes as wt
    from trisession.admin_auth import _K32, read_path_security_info, verify_protected_path
    from trisession.worktree_acl import _open, _READ_CONTROL
    info = read_path_security_info(path)
    if not info.get('isFile') or not verify_protected_path(path, private=False):
        raise PermissionError('initial phase input path is not protected')
    with _open(path, access=_READ_CONTROL | 1, share=1) as (handle, is_dir):
        if is_dir:
            raise PermissionError('initial phase input is not a file')
        buf, count = ctypes.create_string_buffer(1048577), wt.DWORD()
        if not _K32.ReadFile(handle, buf, len(buf), ctypes.byref(count), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if not 0 < count.value <= 1048576:
            raise ValueError('invalid initial phase input size')
        return buf.raw[:count.value]


def _require_transition_sentinel(sentinel) -> None:
    if (sentinel._thread is None or not sentinel._thread.is_alive()
            or not sentinel._initial_handle or not sentinel._stop_event):
        raise PermissionError('transition pipe sentinel is not active')


def _stop_transition_sentinel(sentinel) -> None:
    from trisession.lifecycle import LifecycleLockRetained
    try:
        sentinel.stop()
        if ((sentinel._thread is not None and sentinel._thread.is_alive())
                or sentinel._initial_handle or sentinel._stop_event):
            raise RuntimeError('transition pipe handles remain live')
    except BaseException as exc:
        raise LifecycleLockRetained('transition pipe shutdown was not confirmed') from exc


def recover_phase_transition(bootstrap: dict, shared: dict, *, elevated_desktop_sid: str,
                             config_dir: Path) -> str:
    """Explicitly recover a preparing marker; never called by coordinator startup."""
    from trisession.admin_auth import AdminPipeServer
    from trisession.lifecycle import LifecycleLockRetained, transition_lifecycle, verify_transition_state, verify_phase_parent_acl
    verify_policy_transition(bootstrap, shared, elevated_desktop_sid=elevated_desktop_sid)
    config_dir = Path(config_dir)
    if config_dir != Path(shared['protected_config_root']):
        raise ValueError('invalid phase recovery location')
    active = config_dir / 'deployment.json'
    marker = config_dir / 'phase-transition.json'
    before_file = config_dir / 'deployment.bootstrap.recovery.json'
    after_file = config_dir / 'deployment.shared.recovery.json'
    commit_file = config_dir / 'phase-transition.committed.staged.json'
    sid = shared['service_sid']
    with transition_lifecycle(bootstrap, config_dir, desktop_sid=elevated_desktop_sid,
                              desktop_session=_transition_desktop_session(shared)):
        verify_phase_parent_acl(shared, config_dir)
        before, after = _read_protected_phase_file(before_file, sid), _read_protected_phase_file(after_file, sid)
        preparing, committed = make_phase_transition_records(before, after, elevated_desktop_sid=elevated_desktop_sid)
        if _strict_phase_json(before) != bootstrap or _strict_phase_json(after) != shared:
            raise ValueError('phase recovery snapshots do not match frozen policy')
        actual_marker = _strict_phase_json(_read_protected_phase_file(marker, sid))
        if actual_marker != preparing:
            raise ValueError('phase_transition_corrupted')
        current = _read_protected_phase_file(active, sid)
        root = verify_enrolled_root(shared)
        outcome = decide_phase_recovery(actual_marker, current, deployment_id=shared['deployment_id'],
                                        ledger_instance_id=shared['ledger_instance_id'],
                                        root_generation=root['generation'])
        if outcome == 'shared_written' and _strict_phase_json(_read_protected_phase_file(commit_file, sid)) != committed:
            raise ValueError('phase_transition_corrupted')
        sentinel = AdminPipeServer(shared['coordinator_pipe'],
                                   lambda _request, _caller: {'ok': False, 'code': 'transition_in_progress'},
                                   allowed_sids=[elevated_desktop_sid], owner_sid='S-1-5-32-544')
        attempted = False
        try:
            sentinel.start()
            _require_transition_sentinel(sentinel)
            if outcome == 'shared_written':
                with commit_file.open('r+b') as handle:
                    handle.flush()
                    os.fsync(handle.fileno())
            attempted = True
            if outcome == 'bootstrap_unchanged':
                marker.unlink()
                verify_transition_state(bootstrap, config_dir, expected_phase='bootstrap',
                                        expected_config_sha256=preparing['bootstrap_sha256'])
            else:
                _require_transition_sentinel(sentinel)
                os.replace(commit_file, marker)
                verify_transition_state(shared, config_dir, expected_phase='shared',
                                        expected_config_sha256=committed['shared_sha256'])
            return outcome
        except BaseException as exc:
            if attempted:
                raise LifecycleLockRetained('phase recovery outcome is uncertain') from exc
            raise
        finally:
            _stop_transition_sentinel(sentinel)


def verify_enrolled_root(shared: dict) -> dict:
    """Read back the original Codex trust root from the existing isolated ledger."""
    if not isinstance(shared, dict) or shared.get("shared_ledger_test") is not True:
        raise ValueError("shared deployment is invalid")
    issuer = shared["trusted_issuers"]["codex-independent"]
    ledger = Path(shared["state_root"]) / "real" / "hub.sqlite3"
    from trisession.admin_auth import verify_protected_path
    if not verify_protected_path(ledger, service_sid=shared["service_sid"], private=True, exact_trust=True):
        raise PermissionError("shared ledger ACL or physical path is not protected")
    with closing(sqlite3.connect(ledger.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
            raise ValueError("shared ledger must use DELETE journaling")
        root = db.execute("SELECT subject,token_sha256,revoked_at,generation,issuer_id,deployment_id,"
                          "ledger_instance_id,public_session_sha256 FROM acceptor_trust_root WHERE id=1").fetchone()
        validity = db.execute("SELECT valid_until FROM acceptor_trust_root WHERE id=1").fetchone()
        meta = db.execute("SELECT deployment_id,ledger_instance_id FROM ledger_meta WHERE id=1").fetchone()
        expected = ("codex", issuer["fingerprint_sha256"], "", 1, "codex-independent",
                    shared["deployment_id"], shared["ledger_instance_id"], issuer["acceptor_session_sha256"])
        if root is None or tuple(root) != expected or validity is None or validity[0] != "" or meta is None or tuple(meta) != (
                shared["deployment_id"], shared["ledger_instance_id"]):
            raise ValueError("enrolled Codex root or ledger identity did not match")
    return {"ok": True, "generation": 1, "deployment_id": shared["deployment_id"],
            "ledger_instance_id": shared["ledger_instance_id"], "fingerprint_prefix": expected[1][:12]}


def make_endpoint_records(shared: dict, targets: dict, *, dsh_session_sha256: str) -> dict:
    """Generate private records only after the caller verifies live host metadata.

    Caller supplies DSH's digest from its independently pinned host evidence;
    this helper cannot establish that any desktop session is currently alive.
    """
    roles = {"dsh", "opencode", "kimiwork", "kimicode", "antigravity"}
    if (not isinstance(shared, dict) or shared.get("shared_ledger_test") is not True
            or not isinstance(targets, dict) or set(targets) != roles
            or not isinstance(dsh_session_sha256, str) or not _HEX.fullmatch(dsh_session_sha256)):
        raise ValueError("shared endpoint inputs are incomplete")
    state = Path(shared["state_root"])
    parent = Path(shared["attempt_worktree"]["worktree_parent"])
    desktop = shared["dsh_medium_client_sid"]
    if not state.is_absolute() or not parent.is_absolute() or not _SID.fullmatch(desktop):
        raise ValueError("shared endpoint paths or desktop identity are invalid")
    expected = {host: shared[host + "_manual"]["session_sha256"] for host in _VERSIONS}
    expected.update(dsh=dsh_session_sha256, opencode=shared["opencode_pilot"]["session_sha256"])
    native = {"dsh": "dsh-desktop", "opencode": "opencode-desktop", "kimiwork": "kimi-work-desktop",
              "kimicode": "kimi-code-desktop", "antigravity": "antigravity-desktop"}
    records = {}
    for role in sorted(roles):
        target = targets[role]
        if (not isinstance(target, dict) or set(target) != {"sessionId", "host", "workspace", "account"}
                or any(not isinstance(v, str) or not v for v in target.values())
                or hashlib.sha256(target["sessionId"].encode("utf-8")).hexdigest() != expected[role]
                or role in native and target["host"] != native[role]
                or not Path(target["workspace"]).is_absolute() or ".." in Path(target["workspace"]).parts):
            raise ValueError("shared endpoint target is invalid: " + role)
        records[role] = {"endpointId": role, "hostType": role, "sessionKey": role,
                         "sessionId": target["sessionId"], "host": target["host"],
                         "workspace": target["workspace"], "account": target["account"],
                         "roots": [str(parent)], "allowedClientSids": [desktop],
                         "proofDb": str(state / ("proof-" + role + ".sqlite3"))}
    if len({row["sessionId"] for row in records.values()}) != len(roles):
        raise ValueError("desktop session targets must be distinct")
    return records


def make_codex_worker_endpoint(shared: dict, target: dict) -> dict:
    """Create the optional isolated worktree MCP endpoint record for pinned headless Codex."""
    if not isinstance(shared, dict) or shared.get("shared_ledger_test") is not True:
        raise ValueError("shared endpoint inputs are incomplete")
    state = Path(shared["state_root"])
    parent = Path(shared["attempt_worktree"]["worktree_parent"])
    desktop = shared["dsh_medium_client_sid"]
    if not state.is_absolute() or not parent.is_absolute() or not _SID.fullmatch(desktop):
        raise ValueError("shared endpoint paths or desktop identity are invalid")
    if (not isinstance(target, dict)
            or not {"sessionId", "host", "workspace", "account"} <= set(target)
            or any(not isinstance(target[k], str) or not target[k] for k in ("sessionId", "host", "workspace", "account"))
            or target["host"] != "codex-desktop"
            or codex_acceptor_digest(target["sessionId"]) != shared["trusted_issuers"]["codex-independent"]["acceptor_session_sha256"]
            or not Path(target["workspace"]).is_absolute() or ".." in Path(target["workspace"]).parts):
        raise ValueError("shared codex worker endpoint target is invalid")
    return {
        "endpointId": "codex",
        "hostType": "codex",
        "sessionKey": "codex",
        "sessionId": target["sessionId"],
        "host": target["host"],
        "workspace": target["workspace"],
        "account": target["account"],
        "roots": [str(parent)],
        "allowedClientSids": [desktop],
        "proofDb": str(state / "proof-codex.sqlite3"),
    }


def make_native_connections(shared: dict) -> tuple[dict, dict]:
    """Create per-host secrets and registration hashes; deliver secrets only to their host."""
    if not isinstance(shared, dict) or shared.get("shared_ledger_test") is not True:
        raise ValueError("shared deployment is invalid")
    client_secrets = {role: {"connectionId": prefix + secrets.token_hex(12), "connectionProof": secrets.token_hex(32)}
                      for role, prefix in (("dsh", "DSH-"), ("opencode", "OC-"))}
    all_ids = [value["connectionId"] for value in client_secrets.values()] + [shared[host + "_manual"]["connection_id"] for host in _VERSIONS]
    all_proofs = [value["connectionProof"] for value in client_secrets.values()] + [shared[host + "_manual"]["connection_proof"] for host in _VERSIONS]
    if len(set(all_ids)) != 5 or len(set(all_proofs)) != 5:
        raise ValueError("host connection material must be unique")
    private = {role: {"id": item["connectionId"], "sha256": hashlib.sha256(item["connectionProof"].encode("ascii")).hexdigest()}
               for role, item in client_secrets.items()}
    return client_secrets, private


def assemble_test_inputs(paths: dict, *, test_root: Path, codex_workspace: Path, codex_evidence: Path,
                         service_sid: str, signer_sid: str, desktop_sid: str, desktop_session: int,
                         codex_public_key: str, manual_public_keys: dict, pilot_base: str = '') -> dict:
    """Assemble one coherent plan in memory after the pinned-target preflight.

    Contains secret connection material: caller must not log or expose the result.
    Real key ACLs, native host liveness and phase transition are separate gates.
    """
    targets = load_pinned_targets(paths, test_root=test_root, codex_workspace=codex_workspace,
                                  codex_evidence=codex_evidence)
    return assemble_preflight_targets(targets, test_root=test_root, service_sid=service_sid,
        signer_sid=signer_sid, desktop_sid=desktop_sid, desktop_session=desktop_session,
        codex_public_key=codex_public_key, manual_public_keys=manual_public_keys, pilot_base=pilot_base)


def assemble_preflight_targets(targets: dict, *, test_root: Path, service_sid: str, signer_sid: str,
                               desktop_sid: str, desktop_session: int, codex_public_key: str,
                               manual_public_keys: dict, pilot_base: str,
                               verifier_sid: str = "") -> dict:
    """Assemble only targets already captured in the administrator-only preflight."""
    if not isinstance(manual_public_keys, dict) or set(manual_public_keys) != set(_VERSIONS):
        raise ValueError("three independent host public keys are required")
    tag = Path(test_root).name.rsplit("-", 1)[-1]
    manual = {host: {"public_key_hex": manual_public_keys[host],
                     "session_sha256": hashlib.sha256(targets[host]["sessionId"].encode()).hexdigest()}
              for host in _VERSIONS}
    shared = make_policy(test_root, tag, service_sid=service_sid, signer_sid=signer_sid,
                         desktop_sid=desktop_sid, desktop_session=desktop_session, codex_key=codex_public_key,
                         codex_session_digest=codex_acceptor_digest(targets["codex"]["sessionId"]),
                         manual_hosts=manual,
                         opencode_session_digest=hashlib.sha256(targets["opencode"]["sessionId"].encode()).hexdigest(),
                         targets_sha256=shared_targets_digest(targets), pilot_base=pilot_base,
                         verifier_sid=verifier_sid)
    external = {role: {key: target[key] for key in ("sessionId", "host", "workspace", "account")}
                for role, target in targets.items() if role != "codex"}
    endpoints = make_endpoint_records(shared, external, dsh_session_sha256=_DSH_SESSION_SHA)
    clients, registrations = make_native_connections(shared)
    bootstrap = make_bootstrap_policy(shared, elevated_desktop_sid=desktop_sid)
    verify_policy_transition(bootstrap, shared, elevated_desktop_sid=desktop_sid)
    return {"shared": shared, "bootstrap": bootstrap, "descriptor": make_coordinator_descriptor(shared),
            "signer_descriptor": make_shared_signer_descriptor(shared),
            **({"verifier_descriptor": make_shared_verifier_descriptor(shared)} if verifier_sid else {}),
            "endpoints": endpoints, "client_secrets": clients, "registrations": registrations,
            "targets": targets, "plan": make_test_plan()}


def seed_shared_ledger(service, shared: dict, targets: dict, *, zcode_target: dict | None = None) -> dict:
    """Serialize the whole one-time seed before exposing any shared pipe."""
    with service.store.lock(), service.op_lock:
        if service._shared_setup_active:
            raise RuntimeError("nested shared initialization is forbidden")
        service._shared_setup_active = True
        try:
            return _seed_shared_ledger_locked(service, shared, targets, zcode_target=zcode_target)
        finally:
            service._shared_setup_active = False


def _require_shared_seed_policy(service, shared: dict, *, require_runtimes: bool = True) -> dict:
    make_coordinator_descriptor(shared)
    dep, _ = service._load_deployment()
    if (service.source != "real" or service.read_only or not service._coordinator_service
            or not service._shared_ledger_test or Path(service.root) != Path(shared["state_root"])
            or not dep or (require_runtimes and not service._approval_deployment_matches(dep))
            or tuple(dep.get(k) for k in ("deployment_id", "ledger_instance_id", "service_sid", "acceptor_client_sid")) != service._shared_identity
            or dep.get("shared_targets_sha256") != service._shared_targets_sha256
            or any(dep.get(k) != shared.get(k) for k in ("deployment_id", "ledger_instance_id", "service_sid", "acceptor_client_sid",
                "coordinator_pipe", "shared_targets_sha256", "attempt_worktree", "opencode_pilot", "kimiwork_manual", "kimicode_manual", "antigravity_manual"))
            or (require_runtimes and set(service._manual_runtimes) != {"kimiwork", "kimicode", "antigravity"})):
        raise PermissionError("shared seed requires the verified protected service and six targets")
    for field in ("state_root", "protected_config_root"):
        if os.path.normcase(os.path.normpath(str(dep.get(field) or ""))) != os.path.normcase(os.path.normpath(str(shared.get(field) or ""))):
            raise PermissionError("shared seed protected root differs")
    for issuer, fields in (("shared-setup", ("key_material", "fingerprint_sha256", "allowed_roles")),
                           ("codex-independent", ("acceptor_p256", "acceptor_session_sha256", "fingerprint_sha256", "allowed_roles"))):
        if any(dep.get("trusted_issuers", {}).get(issuer, {}).get(field) != shared.get("trusted_issuers", {}).get(issuer, {}).get(field)
               for field in fields):
            raise PermissionError("shared seed issuer differs")
    return dep


def _validate_shared_targets(shared: dict, targets: dict) -> None:
    roles = ("codex", "dsh", "kimiwork", "kimicode", "opencode", "antigravity")
    if not isinstance(targets, dict) or set(targets) != set(roles):
        raise ValueError("shared seed needs six targets")
    if shared_targets_digest(targets) != shared.get("shared_targets_sha256"):
        raise ValueError("shared seed targets differ from the protected metadata digest")
    external = {role: {key: targets[role][key] for key in ("sessionId", "host", "workspace", "account")}
                for role in roles if role != "codex"}
    make_endpoint_records(shared, external, dsh_session_sha256=_DSH_SESSION_SHA)
    codex = targets["codex"]
    if (not isinstance(codex, dict) or codex.get("host") != "codex-desktop"
            or codex.get("workspace") != str(_CODEX_WORKSPACE)
            or codex.get("hostVersion") != "0.171.0-alpha.13.2"
            or codex_acceptor_digest(codex.get("sessionId")) != shared["trusted_issuers"]["codex-independent"]["acceptor_session_sha256"]):
        raise ValueError("Codex static target differs from the pinned session")
    for role in roles:
        row = targets[role]
        expected = ("0.2.2-rc.5" if role == "dsh" else "2.4.2" if role == "opencode"
                    else "0.171.0-alpha.13.2" if role == "codex" else _VERSIONS[role])
        if not isinstance(row, dict) or row.get("hostVersion") != expected or not str(row.get("account") or "").strip():
            raise ValueError("shared static host version or account differs: " + role)


def _assert_no_orphan_business_state(db: sqlite3.Connection) -> None:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("branches", "attempts", "receipts", "messages", "message_receipts",
                  "opencode_wakes", "plan_confirmations", "consumed_grants"):
        if table in tables and db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise RuntimeError("shared ledger contains orphan business state; preserve state")
    if "events" in tables:
        events = db.execute("SELECT count(*), coalesce(sum(CASE WHEN type='acceptor_root.enrolled' THEN 0 ELSE 1 END),0) FROM events").fetchone()
        if events[0] > 1 or events[1]:
            raise RuntimeError("shared ledger contains unexpected events; preserve state")


def _seed_shared_ledger_locked(service, shared: dict, targets: dict, *, zcode_target: dict | None = None) -> dict:
    """Create only unverified bindings and an unconfirmed test plan in a fresh ledger.

    The protected service must already be running under its verified identity.
    This does not claim host liveness, reserve worktrees, dispatch, or confirm a plan.
    If any step fails, preserve the partially initialized ledger and stop; retrying
    it as an empty deployment is forbidden.
    """
    from trisession.admin_auth import sign_operation_grant
    roles = ("codex", "dsh", "kimiwork", "kimicode", "opencode", "antigravity")
    dep = _require_shared_seed_policy(service, shared)
    _validate_shared_targets(shared, targets)
    if zcode_target:
        targets = {**targets, "zcode": zcode_target}
        roles += ("zcode",)
    if service.store.rows("tasks") or service.store.rows("bindings"):
        raise RuntimeError("shared seed requires a fresh ledger; preserve partial state")
    with service.store.connect() as db:
        _assert_no_orphan_business_state(db)
    secret = dep["trusted_issuers"]["shared-setup"]["key_material"]
    if not secret or dep["trusted_issuers"]["shared-setup"]["fingerprint_sha256"] != hashlib.sha256(secret.encode()).hexdigest():
        raise PermissionError("shared setup issuer is unverified")

    def grant(action: str) -> None:
        controller, generation = service._read_live_control_state()
        if controller != "codex":
            raise PermissionError("shared seed requires the Codex controller")
        service.set_operation_grant(sign_operation_grant(
            secret=secret, issuer_id="shared-setup", role="codex", action=action,
            ledger_id=shared["ledger_instance_id"], deployment_id=shared["deployment_id"],
            control_generation=generation, binding_generation=str((service.binding("codex") or {}).get("generation", 0))))

    try:
        for role in roles:
            row = targets[role]
            grant("bind")
            created = service.bind(role=role, harness=role, host=row["host"], session_id=row["sessionId"],
                                   account=row["account"], workspace=row["workspace"], host_version=row["hostVersion"],
                                   transport="self" if role == "codex" else "mcp-claim", verified=False,
                                   evidence={"method": "pinned-static-preflight", "verificationStage": "preflight_static_only",
                                             "liveCallbackVerified": False, "checked_at": datetime.now(timezone.utc).isoformat()})
            if str(created["binding"].get("verified")) != "0":
                raise RuntimeError("static target must not be marked as live verified")
        if shared.get("production_mode") is True:
            return {"verificationStage": "preflight_static_only", "liveCallbackVerified": False,
                    "dispatchCount": 0}
        grant("create_task")
        task = service.create_task(title="Team up 六端联测试点", scope="隔离测试任务；仅使用各自授权的独立工作树。",
                                   plan=make_test_plan(), require_plan_confirm=True)["task"]["task_id"]
        if service._plan_confirmed(task):
            raise RuntimeError("shared seed must leave the plan unconfirmed")
        return {"taskId": task, "verificationStage": "preflight_static_only", "liveCallbackVerified": False,
                "planConfirmed": False, "dispatchCount": 0}
    finally:
        service.set_operation_grant(None)


def seed_or_check_shared_ledger(service, shared: dict, config_dir: Path) -> dict:
    """Seed a protected fresh ledger or reject a partial prior initialization."""
    with service.store.lock(), service.op_lock:
        return _seed_or_check_shared_ledger_locked(service, shared, config_dir)


def _seed_or_check_shared_ledger_locked(service, shared: dict, config_dir: Path) -> dict:
    _require_shared_seed_policy(service, shared)
    targets, status = _preflight_shared_ledger_locked(service, shared, config_dir)
    if status["state"] == "fresh":
        zcode_target = targets.pop("zcode", None)
        return seed_shared_ledger(service, shared, targets, zcode_target=zcode_target)
    return status


def preflight_shared_ledger(service, shared: dict, config_dir: Path) -> dict:
    """Read-only target/ledger validation before runtime creation or recovery."""
    with service.store.lock(), service.op_lock:
        _, status = _preflight_shared_ledger_locked(service, shared, config_dir)
        return status


def _preflight_shared_ledger_locked(service, shared: dict, config_dir: Path) -> tuple[dict, dict]:
    _require_shared_seed_policy(service, shared, require_runtimes=False)
    return _read_shared_preflight(shared, config_dir, ledger_path=service.store.db_path)


def preflight_shared_filesystem(shared: dict, config_dir: Path) -> dict:
    """Read protected target and existing bootstrap ledger before constructing Service."""
    _, status = _read_shared_preflight(shared, config_dir)
    return status


def _read_shared_preflight(shared: dict, config_dir: Path, *, ledger_path: Path | None = None) -> tuple[dict, dict]:
    from trisession.admin_auth import verify_protected_path
    from trisession.core import Service
    make_coordinator_descriptor(shared)
    config_dir = Path(config_dir)
    if config_dir != Path(shared.get("protected_config_root", "")) or not config_dir.is_absolute():
        raise PermissionError("shared seed configuration path differs")
    target_path = config_dir / "six-targets.json"
    if not verify_protected_path(target_path, service_sid=shared["service_sid"], private=True, exact_trust=True):
        raise PermissionError("shared target metadata is not protected")
    raw = target_path.read_bytes()
    if not 0 < len(raw) <= 65536:
        raise ValueError("shared target metadata size is invalid")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate shared target field")
            result[key] = value
        return result
    targets = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    _validate_shared_targets(shared, targets)
    production = shared.get("production_mode") is True
    headless_roles = ()
    if production:
        from trisession.headless_coordinator import read_registration, zcode_endpoint

        _, headless_roles, zcode_pin = read_registration(shared, config_dir)
        if zcode_pin:
            endpoint = zcode_endpoint(shared, zcode_pin)
            targets["zcode"] = {
                **{key: endpoint[key] for key in ("sessionId", "host", "workspace", "account")},
                "hostVersion": zcode_pin["version"],
            }
    ledger = Path(ledger_path) if ledger_path is not None else Path(shared["state_root"]) / "real" / "hub.sqlite3"
    if not verify_protected_path(ledger, service_sid=shared["service_sid"], private=True, exact_trust=True):
        raise PermissionError("shared bootstrap ledger is not protected")
    from trisession.shared_rebind import committed

    with closing(sqlite3.connect(ledger.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tasks = [dict(row) for row in db.execute("SELECT task_id,source,plan_json FROM tasks")]
        bindings = [dict(row) for row in db.execute("SELECT * FROM bindings")]
        rebound_roles = {row["role"] for row in bindings if committed(db, shared, row["role"], row)}
        table_names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        pool_parents = set()
        pool_children = {}
        if production:
            try:
                if "dispatch_pool_approvals" in table_names:
                    for (ptask,) in db.execute("SELECT task_id FROM dispatch_pool_approvals"):
                        if not isinstance(ptask, str) or not ptask:
                            raise RuntimeError("shared pool approval task id is invalid")
                        pool_parents.add(ptask)
                if "dispatch_pool_runs" in table_names:
                    for exec_tid, parent_tid, child_role in db.execute(
                        "SELECT execution_task_id, task_id, role FROM dispatch_pool_runs "
                        "WHERE execution_task_id IS NOT NULL"
                    ):
                        if (not isinstance(exec_tid, str) or not exec_tid
                                or not isinstance(parent_tid, str) or not parent_tid
                                or not isinstance(child_role, str) or not child_role
                                or exec_tid in pool_children):
                            raise RuntimeError("shared pool execution mapping is invalid or duplicated")
                        pool_children[exec_tid] = (parent_tid, child_role)
            except sqlite3.Error as exc:
                raise RuntimeError("shared pool ledger schema is invalid") from exc
        if not tasks and not bindings:
            _assert_no_orphan_business_state(db)
    if not tasks and not bindings:
        return targets, {"state": "fresh", "liveCallbackVerified": False}
    if ((not production and len(tasks) != 1) or any(task.get("source") != "real" for task in tasks)
            or len(bindings) != len(targets)
            or {row.get("role") for row in bindings} != targets.keys()):
        raise RuntimeError("shared ledger initialization is partial; preserve state")
    plans_by_task = {
        task["task_id"]: Service.normalize_plan(json.loads(task["plan_json"]))
        for task in tasks
    }
    if pool_parents - plans_by_task.keys():
        raise RuntimeError("shared pool approval references missing parent task")

    def _single_merge_lead(entries):
        merges = [entry["participant"] for entry in entries if entry["write_scope"] == "scope:merge"]
        if len(merges) != 1:
            raise RuntimeError("shared task plan must define exactly one scope:merge controller")
        return merges[0]

    for task in tasks:
        tid = task["task_id"]
        plan = plans_by_task[tid]
        child_info = pool_children.get(tid)
        if child_info is not None:
            parent_tid, child_role = child_info
            if (tid in pool_parents or parent_tid == tid or parent_tid in pool_children
                    or parent_tid not in pool_parents or parent_tid not in plans_by_task):
                raise RuntimeError("shared pool execution task has invalid parent graph")
            lead = _single_merge_lead(plans_by_task[parent_tid])
            if any(entry["write_scope"] == "scope:merge" for entry in plan):
                raise RuntimeError("shared pool child plan must not include scope:merge")
            branch_roles = [entry["participant"] for entry in plan if entry["write_scope"] == "scope:branch"]
            if branch_roles != [child_role]:
                raise RuntimeError("shared pool child plan worker does not match run role")
            Service._require_six_host_plan(
                plan,
                allow_subset=production,
                allow_codex_solo=(lead == "codex" and child_role == "codex"),
                allow_pool_solo=(lead == "codex" and child_role == "codex"),
                allow_zcode="zcode" in targets,
                lead_role=lead,
            )
        else:
            lead = _single_merge_lead(plan) if production else "codex"
            Service._require_six_host_plan(
                plan,
                allow_subset=production,
                allow_codex_solo=(production and lead == "codex" and ("codex" in headless_roles or len(plan) == 1)),
                allow_pool_solo=(tid in pool_parents),
                allow_zcode="zcode" in targets,
                lead_role=lead,
            )
    for row in bindings:
        role = row["role"]
        target = targets[role]
        checks = {"host": "host", "workspace": "workspace", "account": "account", "host_version": "hostVersion"}
        if role not in rebound_roles:
            checks["session_id"] = "sessionId"
        if (row.get("harness") != role or row.get("transport") != ("self" if role == "codex" else "mcp-claim")
                or row.get("revoked_at") or any(row.get(key) != target.get(value) for key, value in checks.items())):
            raise RuntimeError("shared binding changed; preserve state")
    status = {"state": "existing", "liveCallbackVerified": False}
    if not production:
        status["taskId"] = tasks[0]["task_id"]
    return targets, status


def make_coordinator_descriptor(shared: dict) -> dict:
    """Return the public, non-secret pipe identity descriptor."""
    dep = shared.get("deployment_id", "") if isinstance(shared, dict) else ""
    match = SIX_DEPLOYMENT_RE.fullmatch(dep)
    if (not match or shared.get("shared_ledger_test") is not True
            or (shared.get("production_mode") is True) != (match[1] == "PROD")
            or shared.get("coordinator_pipe") != "\\\\.\\pipe\\teamup-r9-six-" + match[2]
            or not isinstance(shared.get("service_sid"), str) or not _SID.fullmatch(shared["service_sid"])
            or shared.get("service_sid_mode") != "token_user"):
        raise ValueError("shared coordinator descriptor is invalid")
    return {"deployment_id": dep, "coordinator_pipe": shared["coordinator_pipe"],
            "service_sid": shared["service_sid"], "service_sid_mode": "token_user",
            "pipe_io_timeout_sec": shared["pipe_io_timeout_sec"]}


def make_shared_signer_descriptor(shared: dict) -> dict:
    """Build the minimum signer descriptor; publish only to signer-config ACL."""
    coordinator = make_coordinator_descriptor(shared)
    tag = coordinator['deployment_id'].rsplit('-', 1)[-1]
    signer = shared.get('acceptor_client_sid')
    desktop = shared.get('approval_client_sid')
    issuer = (shared.get('trusted_issuers') or {}).get('codex-independent') or {}
    public = issuer.get('acceptor_p256')
    session = issuer.get('acceptor_session_sha256')
    fingerprint = issuer.get('fingerprint_sha256')
    if (not isinstance(signer, str) or not _SID.fullmatch(signer)
            or not isinstance(desktop, str) or not _SID.fullmatch(desktop)
            or len({signer, desktop, coordinator['service_sid']}) != 3
            or shared.get('ledger_instance_id') != coordinator['deployment_id'].replace("DEP-", "LEDGER-", 1)
            or not isinstance(public, str) or not _KEY.fullmatch(public)
            or not isinstance(session, str) or not _HEX.fullmatch(session)
            or fingerprint != hashlib.sha256(bytes.fromhex(public)).hexdigest()
            or issuer.get('allowed_roles') != ['codex']):
        raise ValueError('shared signer descriptor source is invalid')
    return {'pipe': coordinator['coordinator_pipe'], 'coordinatorSid': coordinator['service_sid'],
            'signerSid': signer, 'deploymentId': coordinator['deployment_id'],
            'ledgerId': shared['ledger_instance_id'], 'keyName': 'teamup-codex-acceptor-' + tag,
            'keyPublic': public, 'fingerprint': fingerprint, 'sessionDigest': session}


def make_shared_verifier_descriptor(shared: dict) -> dict:
    """Build the minimum verifier descriptor; publish only to verifier-config ACL."""
    coordinator = make_coordinator_descriptor(shared)
    verifier = shared.get('verifier_client_sid')
    desktop = shared.get('approval_client_sid')
    if (not isinstance(verifier, str) or not _SID.fullmatch(verifier)
            or not isinstance(desktop, str) or not _SID.fullmatch(desktop)
            or len({verifier, desktop, coordinator['service_sid'], str(shared.get('acceptor_client_sid') or '')}) != 4):
        raise ValueError('shared verifier descriptor source is invalid')
    return {
        'pipeName': coordinator['coordinator_pipe'],
        'coordinatorSid': coordinator['service_sid'],
        'verifierSid': verifier,
        'deploymentId': coordinator['deployment_id'],
        'ledgerId': shared['ledger_instance_id'],
    }


def make_dsh_client_config(shared: dict, endpoint: dict, credential: dict, *, root: Path, port: int) -> dict:
    """Build a new guarded DSH config; caller must protect and install it explicitly."""
    root = Path(root)
    make_coordinator_descriptor(shared)
    if (not root.is_absolute() or root != Path(shared.get("state_root", "")).parent or endpoint.get("endpointId") != "dsh"
            or endpoint.get("hostType") != "dsh" or endpoint.get("host") != "dsh-desktop"
            or not isinstance(credential, dict) or set(credential) != {"connectionId", "connectionProof"}
            or not re.fullmatch(r"DSH-[a-f0-9]{24}", str(credential.get("connectionId") or ""))
            or not _HEX.fullmatch(str(credential.get("connectionProof") or ""))
            or type(port) is not int or not 1 <= port <= 65535):
        raise ValueError("DSH shared client inputs are invalid")
    public = root / "public"
    client = public / "client"
    python = client / "runtime" / "python.exe"
    runtime = public / "dsh-runtime"
    return {"guard": {"approvalPilot": True, "sharedLedgerPilot": True,
                      "targetSessionId": endpoint["sessionId"],
                      "approvalReceiptLog": str(runtime / "bridge-state" / "accepted-receipts.jsonl"),
                      "toolsManifest": str(client / "mcp" / "tools.json"),
                      "mcp": {"transport": "stdio", "serverName": "trisession", "cwd": str(client),
                              "command": str(python), "failOnStartupError": True,
                              "args": ["-I", "-S", "-B", str(client / "scripts" / "dsh_shared_mcp_entry.py"),
                                       "--transport", "stdio", "--endpoint", "dsh", "--source", "real",
                                       "--mode", "native", "--state-dir", shared["state_root"],
                                       "--config-dir", str(public), "--coordinator-pipe", shared["coordinator_pipe"]],
                              "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                                      "TRISESSION_CONNECTION_ID": credential["connectionId"],
                                      "TRISESSION_CONNECTION_PROOF": credential["connectionProof"],
                                      "TRISESSION_ALLOW_REAL_DELIVERY": "1"}}},
            "bridge": {"host": endpoint["host"], "account": endpoint["account"], "workspace": endpoint["workspace"],
                       "session_id": endpoint["sessionId"], "host_version": "0.2.2-rc.5", "port": port,
                       "allow_real_delivery": True, "token_file": str(runtime / "bridge.token"),
                       "tls_required": True, "tls_cert_file": str(runtime / "dsh-bridge.crt"),
                       "tls_key_file": str(runtime / "dsh-bridge.key"),
                       **({"session_rebind": True} if shared.get("production_mode") is True else {}),
                       "state_file": str(runtime / "bridge-state" / "ledger.json")}}


def make_dsh_bridge_material(shared: dict, endpoint: dict, credential: dict, *, root: Path, port: int,
                             cert_sha256: str) -> dict:
    """Prepare fresh DSH bridge material in memory; the protected publisher owns ACLs."""
    client = make_dsh_client_config(shared, endpoint, credential, root=root, port=port)
    if not isinstance(cert_sha256, str) or not _HEX.fullmatch(cert_sha256):
        raise ValueError("DSH certificate fingerprint is required")
    bridge = client["bridge"]
    token = secrets.token_hex(32)
    if token == credential["connectionProof"]:
        raise RuntimeError("DSH bridge and connection secrets must be distinct")
    return {
        "client": client,
        # The stdio client loads this local projection before contacting the pipe.
        # The coordinator independently loads its authoritative private record.
        "public_endpoint": {key: copy.deepcopy(endpoint[key]) for key in
                            ("endpointId", "hostType", "sessionKey", "sessionId", "host", "account", "workspace", "roots")},
        "private_bridge": {key: bridge[key] for key in
                           ("host", "account", "workspace", "session_id", "host_version", "session_rebind")
                           if key in bridge}
        | {"base_url": f"https://127.0.0.1:{port}", "token_file": "dsh-bridge.token",
           "tls_cert_file": "dsh-bridge.crt", "expected_cert_sha256": cert_sha256,
           "capabilities": ["deliver", "readback", "stop"]},
        "bridge_token": token,
    }


def make_opencode_client_config(shared: dict, endpoint: dict, target: dict, *, root: Path) -> dict:
    """Build the OpenCode plugin configuration; credentials are stored separately."""
    root = Path(root)
    make_coordinator_descriptor(shared)
    if (not root.is_absolute() or root != Path(shared.get("state_root", "")).parent
            or endpoint.get("endpointId") != "opencode" or endpoint.get("host") != "opencode-desktop"
            or target.get("sessionId") != endpoint.get("sessionId")
            or target.get("workspace") != endpoint.get("workspace") or target.get("hostVersion") != "2.4.2"
            or not isinstance(target.get("projectId"), str) or not target["projectId"]
            or not isinstance(target.get("nativeDb"), str) or not Path(target["nativeDb"]).is_absolute()
            or ".." in Path(target["nativeDb"]).parts):
        raise ValueError("OpenCode shared client inputs are invalid")
    public = root / "public"
    client = public / "client"
    return {"plugins": [{"package": str(client / "hosts" / "opencode" / "plugin"), "options": {
        "enabled": True, "source": "real", "sharedLedgerPilot": True, "hostVersion": "2.4.2",
        "sessionRebind": shared.get("production_mode") is True,
        "targetSessionId": endpoint["sessionId"], "targetProjectId": target["projectId"],
        "targetDirectory": endpoint["workspace"], "pythonExe": str(client / "runtime" / "python.exe"),
        "stateDir": str(public), "configDir": str(public), "connectionFile": str(public / "opencode-connection.json"),
        "wake": {"enabled": True, "nativeDb": target["nativeDb"], "host": "opencode-desktop", "account": endpoint["account"]},
    }}]}


def make_kimi_plugin_manifests(shared: dict, *, root: Path) -> dict:
    """Build both Kimi manifests for the one protected shared pipe."""
    from trisession.kimiwork_bridge import plugin_manifest
    root = Path(root)
    desc = make_coordinator_descriptor(shared)
    if not root.is_absolute() or root != Path(shared["state_root"]).parent:
        raise ValueError("Kimi client root is invalid")
    tag = shared["deployment_id"].rsplit("-", 1)[-1]
    client = root / "public" / "client"
    python = client / "runtime" / "python.exe"
    pipe = desc["coordinator_pipe"].rsplit("\\", 1)[-1]
    return {"kimiwork": plugin_manifest(client, python, pipe, desc["service_sid"],
                                        market="teamup-kw-r9-" + tag, host="kimiwork", shared=True),
            "kimicode": plugin_manifest(client, python, pipe, desc["service_sid"], host="kimicode", shared=True)}


def make_shared_publication(assembled: dict, *, root: Path, dsh_port: int, dsh_cert_sha256: str) -> dict:
    """Describe protected files in memory; caller must publish with the specified ACLs.

    Values include connection secrets and native session identifiers. Never log or
    put this mapping in diagnostics; only write it into the corresponding roots.
    """
    base_keys = {
        'shared', 'bootstrap', 'descriptor', 'signer_descriptor', 'endpoints',
        'client_secrets', 'registrations', 'targets', 'plan',
    }
    allowed_keys = base_keys | ({'verifier_descriptor'} if isinstance(assembled, dict) and assembled.get('shared', {}).get('verifier_client_sid') else set())
    if not isinstance(assembled, dict) or set(assembled) != allowed_keys:
        raise ValueError('shared launch inputs are incomplete')
    shared, bootstrap = assembled['shared'], assembled['bootstrap']
    if shared.get('verifier_client_sid') and assembled['verifier_descriptor'] != make_shared_verifier_descriptor(shared):
        raise ValueError('shared verifier descriptor changed')
    verify_policy_transition(bootstrap, shared, elevated_desktop_sid=shared.get('approval_client_sid', ''))
    root = Path(root)
    if root != Path(shared['state_root']).parent or assembled['descriptor'] != make_coordinator_descriptor(shared):
        raise ValueError('shared launch root or coordinator descriptor changed')
    if assembled['signer_descriptor'] != make_shared_signer_descriptor(shared):
        raise ValueError('shared signer descriptor changed')
    endpoints, targets, credentials = assembled['endpoints'], assembled['targets'], assembled['client_secrets']
    if (set(endpoints) != {'dsh', 'opencode', 'kimiwork', 'kimicode', 'antigravity'}
            or set(credentials) != {'dsh', 'opencode'}
            or shared_targets_digest(targets) != shared['shared_targets_sha256']):
        raise ValueError('shared launch endpoints or target digest changed')
    bridge = make_dsh_bridge_material(shared, endpoints['dsh'], credentials['dsh'], root=root,
                                      port=dsh_port, cert_sha256=dsh_cert_sha256)
    if shared.get("production_mode") is not True:
        bridge['client']['bridge'].update(lifecycle_stop_file=str(root / 'public/dsh-runtime/stop'),
                                          lifecycle_expires_at=int((time.time() + 180 * 60) * 1000))
    native_regs = assembled['registrations']
    for role in ('dsh', 'opencode'):
        expected = {'id': credentials[role]['connectionId'],
                    'sha256': hashlib.sha256(credentials[role]['connectionProof'].encode('ascii')).hexdigest()}
        if native_regs.get(role) != expected:
            raise ValueError('native connection registration changed')
    private = {'deployment.json': bootstrap, 'deployment.shared.input.json': shared,
               'six-targets.json': targets, 'dsh.bridge.json': bridge['private_bridge'],
               'dsh-bridge.token': bridge['bridge_token'], 'native-registrations.json': native_regs,
               **{'mcp/' + role + '.json': value for role, value in endpoints.items()}}
    public = {'coordinator-client.json': assembled['descriptor'],
              'mcp/dsh.json': bridge['public_endpoint'], 'dsh-shared-config.json': bridge['client'],
              'dsh-runtime/bridge.token': bridge['bridge_token'],
              'opencode-config.json': make_opencode_client_config(shared, endpoints['opencode'],
                                                                   targets['opencode'], root=root),
              'opencode-connection.json': credentials['opencode']}
    return {'private': private, 'public': public, 'signer': {'connection.json': assembled['signer_descriptor']},
            **({'verifier': {'connection.json': assembled['verifier_descriptor']}} if 'verifier_descriptor' in assembled else {}),
            'plugins': make_kimi_plugin_manifests(shared, root=root)}


def make_dsh_shared_plugin(*, tag: str, config_path: Path, install: Path) -> bytes:
    """Bundle only the pinned guard and bridge with a fresh isolated config path."""
    if (not re.fullmatch(r'[a-f0-9]{8}', tag) or not config_path.is_absolute()
            or not install.is_absolute() or install != _INSTALL
            or config_path.name != 'dsh-shared-config.json'
            or config_path.parent.name != 'public'
            or config_path.parent.parent.name not in (f'TeamUpR9SixTest-{tag}', f'TeamUpR9SixProd-{tag}')
            or not is_allowed_protected_data_root(config_path.parent.parent.parent)):
        raise ValueError('DSH shared plugin paths are invalid')
    name = 'trisession-dsh-shared-' + tag
    wrapper = ("import { readFileSync } from 'node:fs'\nimport * as guard from './guard.js'\n"
               "import * as bridge from './bridge.js'\n"
               "import { mountSharedLifecycle } from './shared_lifecycle.js'\n"
               f"export const name = '{name}'\n"
               "export const inject = ['tools','sessionController','sessions','agents']\n"
               "export async function apply(ctx, options) {\n"
               "  const c=JSON.parse(readFileSync(options.configFile,'utf8'))\n"
               "  if (!c.guard?.targetSessionId || c.guard.targetSessionId!==c.bridge?.session_id || "
               "c.guard.approvalPilot!==true || c.guard.sharedLedgerPilot!==true || "
               "c.bridge.allow_real_delivery!==true || c.bridge.tls_required!==true) throw new Error('shared_config_invalid')\n"
               "  await mountSharedLifecycle(ctx, c, guard, bridge)\n"
               "}\n")
    meta = {'name': '@local/' + name, 'version': '0.1.0', 'private': True, 'type': 'module',
            'exports': {'.': './index.js'}, 'main': 'index.js',
            'files': ['index.js', 'guard.js', 'bridge.js', 'approval_client.js', 'shared_lifecycle.js',
                      'cordis.patch.yml'],
            'peerDependencies': {'@deepseek-ai/cordis': '~4.1.0', '@deepseek-ai/dsh-mcp-client': '0.2.2-rc.5',
                                 '@deepseek-ai/dsh-tools': '0.2.2-rc.5'},
            'dsh': {'bundle': {'patch': './cordis.patch.yml'}}}
    patch = ('- insert:\n    - id: ' + name + '\n      name: "@local/' + name + '"\n'
             '      disabled: true\n      config:\n        configFile: ' + json.dumps(str(config_path)) + '\n')
    files = {'index.js': wrapper.encode(), 'package.json': json.dumps(meta, sort_keys=True).encode(),
             'cordis.patch.yml': patch.encode(),
             'guard.js': (install / 'hosts/dsh/plugin/index.js').read_bytes(),
             'approval_client.js': (install / 'hosts/dsh/plugin/approval_client.js').read_bytes(),
             'shared_lifecycle.js': (install / 'hosts/dsh/plugin/shared_lifecycle.js').read_bytes(),
             'bridge.js': (install / 'dsh-host-bridge/index.js').read_bytes()}
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w:gz') as archive:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo('package/' + name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            archive.addfile(info, io.BytesIO(data))
    return output.getvalue()


def preflight_targets_to_protected_file(request: dict, destination: Path) -> dict:
    """Capture pinned targets before the pilot root exists, without printing them."""
    from trisession.admin_auth import get_current_windows_token_identity, verify_protected_path
    from scripts.codex_final_pilot import protected_write
    caller = get_current_windows_token_identity()
    destination = Path(destination)
    profile = _SHARED_PREP_RE.fullmatch(destination.parent.name)
    if (not isinstance(request, dict) or set(request) != {'paths', 'test_root', 'codex_workspace', 'codex_evidence'}
            or not destination.is_absolute() or destination.name != 'preflight-targets.json'
            or not is_allowed_protected_data_root(destination.parent.parent)
            or not profile
            or not caller.identity_complete or caller.source != 'windows_process_token'
            or caller.integrity_level != 'High' or caller.elevated is not True
            or caller.is_admin is not True or caller.admin_group_enabled is not True
            or caller.admin_group_deny_only is not False or caller.ui_access is not False
            or not verify_protected_path(destination.parent, private=True, exact_trust=True)):
        raise PermissionError('protected target preflight is unavailable')
    root = Path(request['test_root'])
    if (root.name != f"TeamUpR9Six{profile[1]}-{profile[2]}"
            or os.path.normcase(os.path.abspath(root.parent))
            != os.path.normcase(os.path.abspath(destination.parent.parent))):
        raise ValueError('preflight and deployment tags differ')
    targets = load_pinned_targets(request['paths'], test_root=root,
                                  codex_workspace=Path(request['codex_workspace']),
                                  codex_evidence=Path(request['codex_evidence']))
    if destination.exists():
        raise FileExistsError('protected target preflight already exists')
    protected_write(destination, targets)
    if not verify_protected_path(destination, private=True, exact_trust=True):
        raise PermissionError('protected target preflight ACL is invalid')
    return {'ok': True, 'targetsSha256': shared_targets_digest(targets)}


def publish_prepared_shared(request: dict, *, root: Path) -> dict:
    """Create fixed-ACL configuration files from a protected preflight snapshot."""
    from trisession.admin_auth import (_MODIFY_RIGHTS, _REPLACE_CHILD_RIGHTS,
                                      _path_access_is_protected, get_current_windows_token_identity,
                                      verify_protected_path)
    from trisession.antigravity_bridge import desktop_plugin_directory, enrolled_desktop_profile, plugin_files
    caller = get_current_windows_token_identity()
    root = Path(root)
    profile = _SHARED_ROOT_RE.fullmatch(root.name)
    fields = {'targets_file', 'targets_sha256', 'service_sid', 'signer_sid', 'desktop_sid', 'desktop_session',
              'codex_public_key', 'manual_public_keys', 'pilot_base', 'dsh_port', 'dsh_cert_sha256'}
    optional_fields = {'headless_cli', 'verifier_sid'}
    if (not isinstance(request, dict) or not (fields <= set(request) <= fields | optional_fields)
            or not root.is_absolute()
            or not is_allowed_protected_data_root(root.parent)
            or not profile
            or not caller.identity_complete or caller.source != 'windows_process_token'
            or caller.user_sid != request['desktop_sid'] or caller.session_id != request['desktop_session']
            or caller.integrity_level != 'High' or caller.elevated is not True or caller.is_admin is not True
            or caller.admin_group_enabled is not True or caller.admin_group_deny_only is not False
            or caller.ui_access is not False):
        raise PermissionError('shared configuration publication requires the pinned High desktop')
    tag = profile[2]
    target_file = Path(request['targets_file'])
    if target_file != root.parent / f'TeamUpR9Six{profile[1]}Prep-{tag}' / 'preflight-targets.json':
        raise ValueError('protected target snapshot path differs')
    raw = _read_initial_phase_input(target_file)
    targets = _strict_phase_json(raw)
    if shared_targets_digest(targets) != request['targets_sha256']:
        raise ValueError('protected preflight target digest changed')
    verifier_sid = str(request.get('verifier_sid') or '')
    assembled = assemble_preflight_targets(targets, test_root=root, service_sid=request['service_sid'],
        signer_sid=request['signer_sid'], desktop_sid=request['desktop_sid'],
        desktop_session=request['desktop_session'], codex_public_key=request['codex_public_key'],
        manual_public_keys=request['manual_public_keys'], pilot_base=request['pilot_base'],
        verifier_sid=verifier_sid)
    _validate_shared_targets(assembled['shared'], targets)
    publication = make_shared_publication(assembled, root=root, dsh_port=request['dsh_port'],
                                          dsh_cert_sha256=request['dsh_cert_sha256'])
    admins = {'S-1-5-18', 'S-1-5-32-544'}
    roots = {'private': root / 'private', 'public': root / 'public', 'signer': root / 'signer-config'}
    readers = {'private': (request['service_sid'], ()),
               'public': (request['service_sid'], (request['desktop_sid'],)),
               'signer': (request['signer_sid'], ())}
    if verifier_sid:
        roots['verifier'] = root / 'verifier-config'
        readers['verifier'] = (verifier_sid, ())
    if 'headless_cli' in request:
        from trisession.headless_coordinator import HEX, ROLES, SUPPORTED_CLI_ROLES, zcode_endpoint

        cli = request['headless_cli']
        def _valid_cli_spec(role_name: str, spec: object) -> bool:
            required = (
                {'path', 'sha256', 'asarSha256', 'version'} if role_name == 'dsh'
                else {'path', 'sha256', 'entrySha256', 'providerSha256', 'version'} if role_name == 'zcode'
                else {'path', 'sha256', 'version'}
            )
            if not (
                isinstance(spec, dict)
                and set(spec) == required
                and all(isinstance(value, str) and value for value in spec.values())
                and Path(spec['path']).is_absolute()
                and HEX.fullmatch(spec['sha256']) is not None
                and ('asarSha256' not in spec or HEX.fullmatch(spec['asarSha256']) is not None)
                and ('entrySha256' not in spec or HEX.fullmatch(spec['entrySha256']) is not None)
                and len(spec['version']) <= 64
            ):
                return False
            if role_name == 'zcode':
                from scripts.headless_desktop import _verify_pinned_cli_binary

                try:
                    _verify_pinned_cli_binary(role_name, spec, allow_opt_in=True)
                except (OSError, ValueError):
                    return False
            if role_name == 'codex':
                from trisession.admin_auth import directory_physical_identity
                winapps_root = Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'WindowsApps'
                cli_path = Path(spec['path'])
                if not re.fullmatch(
                    re.escape(winapps_root.as_posix()) + r'/OpenAI\.Codex_[A-Za-z0-9._+-]+/app/resources/codex\.exe',
                    cli_path.as_posix(),
                    re.IGNORECASE,
                ):
                    return False
                parent_identity = directory_physical_identity(str(cli_path.parent))
                if (not parent_identity.get('ok') or parent_identity.get('hasReparseAncestor')
                        or Path(parent_identity['realPath']) != cli_path.parent or not cli_path.is_file()
                        or cli_path.resolve(strict=True) != cli_path):
                    return False
                with cli_path.open('rb') as executable:
                    if hashlib.file_digest(executable, 'sha256').hexdigest() != spec['sha256']:
                        return False
            return True
        if (profile[1] != 'Prod' or not isinstance(cli, dict) or not set(ROLES) <= set(cli) <= set(SUPPORTED_CLI_ROLES)
                or any(not _valid_cli_spec(role_name, spec) for role_name, spec in cli.items())):
            raise ValueError('invalid pinned desktop CLI definitions')
        credential = secrets.token_hex(32)
        private_record = {
            'credentialSha256': hashlib.sha256(credential.encode('ascii')).hexdigest(),
        }
        if set(cli) != set(ROLES):
            private_record['roles'] = [role for role in SUPPORTED_CLI_ROLES if role in cli]
        if 'codex' in cli:
            publication['private']['mcp/codex.json'] = make_codex_worker_endpoint(assembled['shared'], targets['codex'])
        if 'zcode' in cli:
            private_record['zcodePin'] = cli['zcode']
            publication['private']['mcp/zcode.json'] = zcode_endpoint(assembled['shared'], cli['zcode'])
        private_record["cliPins"] = {role: cli[role] for role in ("dsh", "zcode") if role in cli}
        publication['private']['headless-runner.json'] = private_record
        publication['public']['headless-runner.json'] = {
            'credential': credential, 'cli': cli, 'desktopSid': request['desktop_sid'],
        }
    plugin_docs = publication.pop('plugins')
    publication['public']['dsh-shared-plugin.tgz'] = make_dsh_shared_plugin(
        tag=tag, config_path=root / 'public' / 'dsh-shared-config.json', install=_INSTALL)
    publication['public']['plugins/kimiwork/kimi.plugin.json'] = plugin_docs['kimiwork']
    publication['public']['plugins/kimicode/kimi.plugin.json'] = plugin_docs['kimicode']
    kw_archive = io.BytesIO()
    with zipfile.ZipFile(kw_archive, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('kimi.plugin.json', json.dumps(plugin_docs['kimiwork'], ensure_ascii=False))
    publication['public']['plugins/kimiwork/teamup-kw-r9.zip'] = kw_archive.getvalue()
    pipe_name = assembled['shared']['coordinator_pipe'].rsplit('\\', 1)[-1]
    client = root / 'public' / 'client'
    ag_directory = (desktop_plugin_directory(enrolled_desktop_profile(request['desktop_sid']))
                    if profile[1] == 'Prod' else None)
    for name, value in plugin_files(client, client / 'runtime/python.exe', pipe_name,
                                    request['service_sid'], shared=True, plugin_directory=ag_directory).items():
        publication['public']['plugins/antigravity/teamupagr9pilot/' + name] = value
    for kind, values in publication.items():
        owner = roots[kind]
        primary, extra = readers[kind]
        for name, value in values.items():
            relative = Path(name)
            path = owner / relative
            if (relative.is_absolute() or '..' in relative.parts or not path.parent.is_dir()
                    or not verify_protected_path(path.parent, service_sid=primary, private=False)
                    or not _path_access_is_protected(path.parent, admins, _MODIFY_RIGHTS | _REPLACE_CHILD_RIGHTS)):
                raise PermissionError('shared publication parent is not protected')
            data = (value if isinstance(value, bytes) else value.encode('utf-8') if isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8'))
            _write_protected_phase_temp(path, data, primary, additional_read_sids=extra)
    pin = request['dsh_cert_sha256']
    for certificate in (root / 'private' / 'dsh-bridge.crt', root / 'public/dsh-runtime/dsh-bridge.crt'):
        der = ssl.PEM_cert_to_DER_cert(certificate.read_text(encoding='ascii'))
        if not hmac.compare_digest(hashlib.sha256(der).hexdigest(), pin):
            raise PermissionError('published DSH TLS certificate does not match the pinned certificate')
    return {'ok': True, 'deploymentId': assembled['shared']['deployment_id'],
            'ledgerId': assembled['shared']['ledger_instance_id'], 'targetsSha256': request['targets_sha256']}


def import_project_baseline(main: Path, staging: Path, bundle: Path, base: str) -> None:
    from scripts.kimiwork_pilot import git
    from trisession.attempt_worktree import _commit, _safe_tree

    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", base):
        raise ValueError("project baseline requires a full commit ID")
    if any(main.iterdir()) or any(staging.iterdir()):
        raise FileExistsError("project baseline requires empty destinations")
    object_format = "sha1" if len(base) == 40 else "sha256"
    git(staging, "init", "--bare", "--quiet", "--template=", f"--object-format={object_format}")
    git(staging, "bundle", "unbundle", str(bundle))
    _commit(staging, base)
    _safe_tree(staging, base)
    git(staging, "update-ref", "refs/heads/pilot-base", base)
    git(staging, "fsck", "--strict", "--no-reflogs", base)
    git(main, "init", "--quiet", "--template=", f"--object-format={object_format}")
    git(main, "bundle", "unbundle", str(bundle))
    git(main, "-c", "core.protectNTFS=true", "-c", "core.symlinks=false",
        "checkout", "--quiet", "--detach", base)
    if git(main, "rev-parse", "HEAD") != base or git(main, "status", "--porcelain=v1", "--untracked-files=all"):
        raise RuntimeError("imported project worktree differs from the approved baseline")


def prepare_shared_base(root: Path, service_sid: str, *, project_bundle: Path | None = None,
                        project_commit: str = "") -> dict:
    """Import the pinned project in production and keep the isolated test fixture."""
    from trisession.admin_auth import get_current_windows_token_identity, verify_protected_path
    from scripts.kimiwork_pilot import git, seed_staging
    from trisession.attempt_worktree import _git_binary
    caller = get_current_windows_token_identity()
    root = Path(root)
    profile = _SHARED_ROOT_RE.fullmatch(root.name)
    if (not root.is_absolute() or not is_allowed_protected_data_root(root.parent)
            or not profile
            or not _SID.fullmatch(service_sid) or not caller.identity_complete
            or caller.source != 'windows_process_token' or caller.integrity_level != 'High'
            or caller.elevated is not True or caller.is_admin is not True
            or caller.admin_group_enabled is not True or caller.admin_group_deny_only is not False
            or caller.ui_access is not False):
        raise PermissionError('shared baseline requires the elevated pilot desktop')
    main, staging, state = root / 'worktree-main', root / 'staging.git', root / f'six-{profile[1].lower()}-{profile[2]}'
    if (not verify_protected_path(root, service_sid=service_sid, private=False)
            or not all(verify_protected_path(path, service_sid=service_sid, private=True, exact_trust=True)
                       for path in (main, staging, state))):
        raise PermissionError('shared baseline directories are not protected')
    git_path = Path(_git_binary())
    if not verify_protected_path(git_path):
        raise PermissionError('Git executable is not protected')
    if any(main.iterdir()) or any(staging.iterdir()):
        raise FileExistsError('shared baseline must start from empty directories')
    if profile[1] == "Prod":
        if (project_bundle is None or not project_bundle.is_absolute()
                or project_bundle != root.with_name("TeamUpR9SixProdPrep-" + profile[2]) / "project.bundle"
                or not verify_protected_path(project_bundle, service_sid=service_sid, private=True, exact_trust=True)):
            raise PermissionError("production project bundle is not protected")
        import_project_baseline(main, staging, project_bundle, project_commit)
        return {"ok": True, "pilotBase": project_commit}
    git(main, 'init', '--quiet', '--template=')
    with (main / 'README.txt').open('xb') as stream:
        stream.write(b'Team up isolated six-host pilot\n')
        stream.flush()
        os.fsync(stream.fileno())
    git(main, 'add', '--', 'README.txt')
    git(main, '-c', 'user.name=Team up pilot', '-c', 'user.email=teamup-pilot@localhost',
        'commit', '--quiet', '-m', 'Isolated pilot base')
    base = git(main, 'rev-parse', 'HEAD')
    if not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', base):
        raise RuntimeError('shared baseline commit is invalid')
    seed_staging(main, staging, state / 'pilot-base.bundle', base)
    if git(staging, 'rev-parse', 'refs/heads/pilot-base') != base:
        raise RuntimeError('shared staging baseline differs')
    return {'ok': True, 'pilotBase': base}


def publish_dsh_tls(root: Path, prep: Path, *, desktop_sid: str, service_sid: str) -> dict:
    """Publish the ephemeral key only with its destination ACL already applied."""
    from trisession.admin_auth import (_MODIFY_RIGHTS, _REPLACE_CHILD_RIGHTS,
                                      _path_access_is_protected, get_current_windows_token_identity,
                                      verify_protected_path)
    caller = get_current_windows_token_identity()
    root, prep = Path(root), Path(prep)
    profile = _SHARED_ROOT_RE.fullmatch(root.name)
    if (not root.is_absolute() or not is_allowed_protected_data_root(root.parent)
            or not profile or prep != root.parent / f'TeamUpR9Six{profile[1]}Prep-{profile[2]}'
            or not _SID.fullmatch(desktop_sid) or not _SID.fullmatch(service_sid) or desktop_sid == service_sid
            or not caller.identity_complete or caller.source != 'windows_process_token'
            or caller.user_sid != desktop_sid or caller.integrity_level != 'High'
            or caller.elevated is not True or caller.is_admin is not True
            or caller.admin_group_enabled is not True or caller.admin_group_deny_only is not False
            or caller.ui_access is not False):
        raise PermissionError('DSH TLS publication requires the pinned High desktop')
    source_key, source_cert = prep / 'tls' / 'dsh-bridge.key', prep / 'tls' / 'dsh-bridge.crt'
    for source in (source_key, source_cert):
        if not verify_protected_path(source, private=True, exact_trust=True):
            raise PermissionError('temporary TLS material is not High-only')
    key, cert = _read_initial_phase_input(source_key), _read_initial_phase_input(source_cert)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(str(source_cert), str(source_key))
    der = ssl.PEM_cert_to_DER_cert(cert.decode('ascii'))
    fingerprint = hashlib.sha256(der).hexdigest()
    admins = {'S-1-5-18', 'S-1-5-32-544'}
    runtime, private = root / 'public' / 'dsh-runtime', root / 'private'
    if any(not _path_access_is_protected(p, admins, _MODIFY_RIGHTS | _REPLACE_CHILD_RIGHTS)
           for p in (runtime, private)):
        raise PermissionError('DSH TLS destination parent is not protected')
    _write_protected_phase_temp(runtime / 'dsh-bridge.key', key, desktop_sid)
    _write_protected_phase_temp(runtime / 'dsh-bridge.crt', cert, desktop_sid)
    _write_protected_phase_temp(private / 'dsh-bridge.crt', cert, service_sid)
    source_key.unlink()
    return {'ok': True, 'certificateSha256': fingerprint}


def run_bootstrap_coordinator(bootstrap: dict, *, config_dir: Path, service_control=None) -> int:
    """Run phase one only under the dedicated non-elevated service identity."""
    from trisession import cli
    from trisession.admin_auth import (get_current_windows_token_identity, load_deployment_config,
                                     matches_service_worker_identity, verify_protected_path)
    os.environ.pop("TRISESSION_ALLOW_REAL_DELIVERY", None)
    config_dir = Path(config_dir)
    if (not config_dir.is_absolute() or config_dir != Path(bootstrap.get("protected_config_root", ""))
            or not verify_protected_path(config_dir, service_sid=bootstrap.get("service_sid", ""), private=True, exact_trust=True)
            or not verify_protected_path(config_dir / "deployment.json", service_sid=bootstrap.get("service_sid", ""), private=True, exact_trust=True)):
        raise PermissionError("bootstrap configuration is not in its protected private directory")
    loaded, error = load_deployment_config(config_dir / "deployment.json")
    raw_bytes = (config_dir / "deployment.json").read_bytes()
    raw = json.loads(raw_bytes.decode("utf-8"))
    caller = get_current_windows_token_identity()
    if (not loaded or loaded["shared_ledger_test"] or bootstrap.get("shared_ledger_test") is not False
            or raw != bootstrap or bootstrap.get("allowed_mcp_client_sids") != []
            or any(field in bootstrap for field in ("approval_client_sid", "dsh_medium_client_sid", "kimiwork_manual",
                                                     "kimicode_manual", "antigravity_manual", "opencode_pilot"))
            or any(loaded[key] != bootstrap[key] for key in ("deployment_id", "ledger_instance_id", "service_sid", "coordinator_pipe"))
            or not matches_service_worker_identity(caller, bootstrap["service_sid"],
                                                   production=loaded.get("production_mode") is True)):
        raise PermissionError("bootstrap coordinator identity or deployment is invalid: " + str(error or "mismatch"))
    return cli.main(["--source", "real", "--mode", "native", "--config-dir", str(config_dir),
                     "--state-dir", bootstrap["state_root"], "coordinator-serve",
                     "--pipe-name", bootstrap["coordinator_pipe"]], _expected_shared_deployment=loaded,
                    _expected_shared_config_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                    **({"_service_control": service_control} if service_control is not None else {}))


def run_shared_coordinator(shared: dict, *, config_dir: Path, service_control=None) -> int:
    """Start the shared coordinator only after its independent root is verified.

    The external launcher must verify the runtime/ACL before executing this code
    and must confirm the bootstrap process and pipe are gone before switching.
    """
    from trisession import cli
    from trisession.admin_auth import (get_current_windows_token_identity, load_deployment_config,
                                     matches_service_worker_identity, verify_protected_path)
    os.environ.pop("TRISESSION_ALLOW_REAL_DELIVERY", None)
    config_dir = Path(config_dir)
    if (not config_dir.is_absolute() or config_dir != Path(shared.get("protected_config_root", ""))
            or not verify_protected_path(config_dir, service_sid=shared.get("service_sid", ""), private=True, exact_trust=True)
            or not verify_protected_path(config_dir / "deployment.json", service_sid=shared.get("service_sid", ""), private=True, exact_trust=True)):
        raise PermissionError("shared configuration is not in its protected private directory")
    loaded, error = load_deployment_config(config_dir / "deployment.json")
    raw_bytes = (config_dir / "deployment.json").read_bytes()
    raw = json.loads(raw_bytes.decode("utf-8"))
    caller = get_current_windows_token_identity()
    make_coordinator_descriptor(shared)
    if (not loaded or raw != shared or loaded.get("shared_ledger_test") is not True
            or any(loaded[key] != shared[key] for key in ("deployment_id", "ledger_instance_id", "service_sid", "coordinator_pipe"))
            or not matches_service_worker_identity(caller, shared["service_sid"],
                                                   production=loaded.get("production_mode") is True)):
        raise PermissionError("shared coordinator identity or deployment is invalid: " + str(error or "mismatch"))
    # CLI acquires the lifetime lock before inspecting the enrolled root/ledger.
    # Confine the opt-in to this worker and do not inherit an old external value.
    os.environ["TRISESSION_ALLOW_REAL_DELIVERY"] = "1"
    try:
        return cli.main(["--source", "real", "--mode", "native", "--config-dir", str(config_dir),
                         "--state-dir", shared["state_root"], "coordinator-serve",
                         "--pipe-name", shared["coordinator_pipe"]], _expected_shared_deployment=loaded,
                        _expected_shared_config_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                        **({"_service_control": service_control} if service_control is not None else {}))
    finally:
        os.environ.pop("TRISESSION_ALLOW_REAL_DELIVERY", None)


def verify_production_dsh_pin(shared: dict, config_dir: Path) -> None:
    """Verify the installation pin before the persistent coordinator exposes its pipe."""
    from trisession.admin_auth import verify_protected_path

    sid = shared["service_sid"]
    manifest = config_dir / "dsh.bridge.json"
    cert = config_dir / "dsh-bridge.crt"
    if not all(verify_protected_path(path, service_sid=sid, private=True, exact_trust=True)
               for path in (manifest, cert)):
        raise PermissionError("production DSH certificate material is not protected")
    cfg = _strict_phase_json(manifest.read_bytes())
    pem = cert.read_text(encoding="ascii")
    if (cfg.get("tls_cert_file") != cert.name
            or hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() != cfg.get("expected_cert_sha256")):
        raise PermissionError("production DSH certificate does not match its installation pin")


def initialize_production_connections(service, shared: dict, config_dir: Path) -> None:
    """Reuse only the two frozen native connection identities from the protected installation."""
    from trisession.admin_auth import get_current_windows_token_identity
    from trisession.approval import register_connection
    from trisession.native_rebind import verify_production_registration

    raw = _read_protected_phase_file(config_dir / "native-registrations.json", shared["service_sid"])
    records = _strict_phase_json(raw)
    if set(records) != {"dsh", "opencode"}:
        raise ValueError("installed native connection set differs")
    with service.store.lock(), service.op_lock:
        caller = get_current_windows_token_identity()
        for role, entry in records.items():
            if not isinstance(entry, dict) or set(entry) != {"id", "sha256"}:
                raise ValueError("installed native connection is invalid")
            if verify_production_registration(service, role, caller, entry["id"], entry["sha256"]):
                continue
            server, _, _, _ = service._load_coordinator_mcp_tool(
                "list_mcp_tasks", {"op": "list_mcp_tasks", "endpoint_id": role, "tool_args": {}},
                caller, approval_setup=True,
            )
            register_connection(server, connection_id=entry["id"], credential_sha=entry["sha256"],
                                _production_startup=True)


def enroll_bootstrap_root(shared: dict, bootstrap: dict, *, elevated_desktop_sid: str) -> dict:
    """Enroll only the frozen independent Codex root through the authenticated pipe."""
    from trisession.admin_auth import call_admin_pipe, get_current_windows_token_identity
    verify_policy_transition(bootstrap, shared, elevated_desktop_sid=elevated_desktop_sid)
    caller = get_current_windows_token_identity()
    if (not caller.identity_complete or caller.source != "windows_process_token" or caller.user_sid != elevated_desktop_sid
            or caller.integrity_level != "High" or caller.elevated is not True
            or caller.is_admin is not True or caller.admin_group_enabled is not True
            or caller.admin_group_deny_only is not False or caller.ui_access is not False):
        raise PermissionError("first enrollment requires the registered high-integrity desktop user")
    issuer = shared["trusted_issuers"]["codex-independent"]
    result = call_admin_pipe(shared["coordinator_pipe"], {
        "op": "enroll", "token_sha256": issuer["fingerprint_sha256"], "issuer_id": "codex-independent",
        "deployment_id": shared["deployment_id"], "ledger_instance_id": shared["ledger_instance_id"],
        "request_id": "six-first-enroll-" + shared["deployment_id"],
    }, timeout_sec=5, expected_server_sid=shared["service_sid"], expected_server_mode="token_user",
       require_server_identity=True)
    if not result.get("ok") or result.get("generation") != 1:
        raise RuntimeError("Codex trust root enrollment was not confirmed")
    return {"ok": True, "generation": 1}


def _verify_no_queued_retirement(shared: dict) -> None:
    from trisession.admin_auth import verify_protected_path
    from trisession.core import TERMINAL_TASK_STATES

    ledger = Path(shared["state_root"]) / "real" / "hub.sqlite3"
    if not verify_protected_path(ledger, service_sid=shared["service_sid"], private=True, exact_trust=True):
        raise PermissionError("retirement ledger is unverified")
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        metadata = db.execute("SELECT deployment_id,ledger_instance_id FROM ledger_meta WHERE id=1").fetchone()
        if metadata != (shared["deployment_id"], shared["ledger_instance_id"]):
            raise PermissionError("retirement ledger identity changed")
        if db.execute(f"SELECT 1 FROM tasks WHERE status NOT IN {TERMINAL_TASK_STATES} LIMIT 1").fetchone():
            raise PermissionError("retirement_active_task")
        if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_task_drafts'").fetchone()
                and db.execute("SELECT 1 FROM shared_task_drafts WHERE state='queued' LIMIT 1").fetchone()):
            raise PermissionError("retirement_approved_queue_retained")


def _seal_shared_worktrees_after_stopped(shared: dict) -> dict:
    """Revoke new writes after the caller has stopped the coordinator and its pipe.

    This does not prove a host or its children stopped. It never updates the ledger.
    newWritesRevoked means the ACL prevents new write handles; already-open write
    handles may remain usable. Failures on one tree do not prevent sealing others.
    """
    from trisession.admin_auth import directory_physical_identity, verify_protected_path
    from trisession.worktree_acl import WindowsWorktreeAcl

    desc = make_coordinator_descriptor(shared)
    tag = desc["deployment_id"].rsplit("-", 1)[-1]
    profile = "Prod" if shared.get("production_mode") is True else "Test"
    root = Path(shared["state_root"]).parent
    attempts = Path(shared["attempt_worktree"]["worktree_parent"])
    ledger = Path(shared["state_root"]) / "real" / "hub.sqlite3"
    if (not root.is_absolute() or not is_allowed_protected_data_root(root.parent)
            or root.name != f"TeamUpR9Six{profile}-{tag}" or attempts != root / "attempts"
            or Path(shared["state_root"]) != root / f"six-{profile.lower()}-{tag}"):
        raise ValueError("shared closeout paths do not match the isolated deployment")
    if not verify_protected_path(root, service_sid=shared["service_sid"], private=False):
        raise PermissionError("shared closeout root is not protected")
    rows, ledger_error = [], None
    has_summary_proof_schema = False
    approved_summary_leads: dict[str, str] = {}
    claimed_attempts: set[tuple[str, str, str]] = set()
    verified_summary_handbacks: set[tuple[str, str, str]] = set()
    summary_root = Path(shared["state_root"]) / "codex-summary"
    if ledger.exists():
        try:
            if not verify_protected_path(ledger, service_sid=shared["service_sid"], private=True, exact_trust=True):
                raise PermissionError("shared closeout ledger is not protected")
            with closing(sqlite3.connect(ledger.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                meta = db.execute("SELECT deployment_id,ledger_instance_id FROM ledger_meta WHERE id=1").fetchone()
                if not meta or tuple(meta) != (shared["deployment_id"], shared["ledger_instance_id"]):
                    raise ValueError("shared closeout ledger identity changed")
                cols = {col[1] for col in db.execute("PRAGMA table_info(attempts)")}
                extra_cols = [c for c in ("worktree_json", "native_delivery_json", "detail", "delivery_id") if c in cols]
                extra_sql = ("," + ",".join(extra_cols)) if extra_cols else ""
                rows = [dict(row) for row in db.execute(
                    "SELECT task_id,role,attempt_no,state,write_state,target_workspace,target_workspace_real,"
                    f"target_workspace_dev,target_workspace_ino{extra_sql} FROM attempts WHERE role IN "
                    "('dsh','opencode','kimiwork','kimicode','antigravity','zcode','codex')")]
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                has_summary_proof_schema = (
                    {"worktree_json", "native_delivery_json", "detail", "delivery_id"} <= cols
                    and {"shared_task_drafts", "task_preauthorizations", "receipts"} <= tables
                )
                if has_summary_proof_schema:
                    from trisession.core import DomainError
                    from trisession.shared_task_start import approved_card, card_execution_roles

                    summary_task_ids = {
                        row["task_id"] for row in rows
                        if row["role"] in ("codex", "antigravity")
                        and Path(str(row["target_workspace"] or "")) == summary_root
                    }
                    for tid in summary_task_ids:
                        try:
                            card = approved_card(db, tid)
                        except (DomainError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                            card = None
                        if (isinstance(card, dict)
                                and card.get("deploymentId") == shared["deployment_id"]
                                and card.get("ledgerId") == shared["ledger_instance_id"]
                                and isinstance(card.get("draft"), dict)):
                            lead = card["draft"].get("leadRole", "codex")
                            if lead in ("codex", "antigravity") and (
                                    "cards" in card["draft"] or lead not in card_execution_roles(card)):
                                approved_summary_leads[tid] = lead
                    if summary_task_ids:
                        for r_tid, r_role, r_att in db.execute(
                            "SELECT task_id,role,attempt_no FROM receipts WHERE kind='claim'"
                        ):
                            if r_tid in summary_task_ids:
                                claimed_attempts.add((str(r_tid), str(r_role), str(r_att)))
                        coord_hb_events: set[tuple[str, str]] = set()
                        if "events" in tables:
                            for e_tid, e_role in db.execute(
                                "SELECT task_id,role FROM events WHERE type='handback.received' AND actor='coordinator'"
                            ):
                                if e_tid in summary_task_ids:
                                    coord_hb_events.add((str(e_tid), str(e_role)))
                        committed_hb_steps: set[str] = set()
                        if "shared_pilot_steps" in tables:
                            for (s_tid,) in db.execute(
                                "SELECT task_id FROM shared_pilot_steps WHERE action='codex_handback' AND state='committed'"
                            ):
                                if s_tid in summary_task_ids:
                                    committed_hb_steps.add(str(s_tid))
                        receipt_cols = {col[1] for col in db.execute("PRAGMA table_info(receipts)")}
                        if {"artifacts_json", "state", "source"} <= receipt_cols:
                            for r_tid, r_role, r_att, r_art in db.execute(
                                "SELECT task_id,role,attempt_no,artifacts_json FROM receipts "
                                "WHERE kind='handback' AND state='accepted' AND source='real'"
                            ):
                                if r_tid not in summary_task_ids:
                                    continue
                                if (str(r_tid), str(r_role)) not in coord_hb_events and str(r_tid) not in committed_hb_steps:
                                    continue
                                try:
                                    arts = json.loads(r_art or "[]")
                                except (ValueError, TypeError):
                                    continue
                                art_path = Path(str(arts[0].get("path") or "")) if (isinstance(arts, list) and len(arts) == 1 and isinstance(arts[0], dict)) else None
                                if (art_path is not None
                                        and arts[0].get("name") == "coordinator_summary"
                                        and art_path.is_absolute()
                                        and ".." not in art_path.parts
                                        and os.path.normcase(os.path.abspath(art_path.parent))
                                        == os.path.normcase(os.path.abspath(summary_root))
                                        and re.fullmatch(r"[a-f0-9]{64}", str(arts[0].get("sha256") or ""))):
                                    verified_summary_handbacks.add((str(r_tid), str(r_role), str(r_att)))
        except (OSError, ValueError, sqlite3.Error) as exc:
            ledger_error = type(exc).__name__
    parent_ok = attempts.exists() and verify_protected_path(attempts, service_sid=shared["service_sid"], private=False)
    scan_error = None if parent_ok else "attempt_root_unavailable_or_unprotected"
    acl = WindowsWorktreeAcl(shared["service_sid"], shared["dsh_medium_client_sid"])
    pending = []
    seen = set()
    summary_ok = None
    summary_ident = None
    for row in rows:
        value = str(row["target_workspace"] or "")
        path = Path(value)
        if row["role"] in ("codex", "antigravity") and path == summary_root:
            if has_summary_proof_schema:
                raw_wt = str(row.get("worktree_json") or "").strip()
                raw_nd = str(row.get("native_delivery_json") or "").strip()
                att_key = (str(row["task_id"]), str(row["role"]), str(row["attempt_no"]))
                if row.get("state") == "handed_back":
                    origin_ok = (
                        row.get("detail") in ("交回：final", "coordinator_aggregate")
                        and att_key in verified_summary_handbacks
                    )
                else:
                    origin_ok = row.get("detail") == "coordinator_aggregate"
                if (approved_summary_leads.get(row["task_id"]) == row["role"]
                        and origin_ok
                        and not str(row.get("delivery_id") or "")
                        and row.get("write_state") in ("not_delivered", "stopped", "closed")
                        and (not raw_wt or raw_wt == "{}")
                        and (not raw_nd or raw_nd == "{}")
                        and att_key not in claimed_attempts):
                    if summary_ok is None:
                        summary_ok = summary_root.exists() and verify_protected_path(
                            summary_root, service_sid=shared["service_sid"], private=True, exact_trust=True
                        )
                        if summary_ok:
                            ident = directory_physical_identity(str(summary_root))
                            if (ident.get("ok") and not ident.get("hasReparseAncestor")
                                    and os.path.normcase(str(ident.get("realPath") or ""))
                                    == os.path.normcase(os.path.abspath(summary_root))
                                    and ident.get("device") and ident.get("inode")):
                                summary_ident = ident
                            else:
                                summary_ok = False
                    if (summary_ok and summary_ident is not None
                            and os.path.normcase(str(row.get("target_workspace_real") or ""))
                            == os.path.normcase(str(summary_ident["realPath"]))
                            and str(row.get("target_workspace_dev") or "") == str(int(summary_ident["device"]))
                            and str(row.get("target_workspace_ino") or "") == str(int(summary_ident["inode"]))):
                        continue
            elif row["role"] == "codex":
                raw_wt = str(row.get("worktree_json") or "").strip()
                if not raw_wt or raw_wt == "{}":
                    if summary_ok is None:
                        summary_ok = summary_root.exists() and verify_protected_path(
                            summary_root, service_sid=shared["service_sid"], private=True, exact_trust=True
                        )
                    if summary_ok:
                        continue
        entry = {"taskId": row["task_id"], "role": row["role"], "attempt": row["attempt_no"],
                 "state": row["state"], "writeState": row["write_state"], "orphan": False,
                 "workspace": value, "newWritesRevoked": False, "noOpenWriteHandles": False,
                 "stopWriteProven": False}
        pending.append((entry, path, row))
        if value:
            seen.add(os.path.normcase(os.path.abspath(path)))
    if parent_ok:
        try:
            for path in attempts.iterdir():
                if os.path.normcase(os.path.abspath(path)) not in seen:
                    entry = {"workspace": str(path), "orphan": True, "state": "unrecorded",
                             "newWritesRevoked": False, "noOpenWriteHandles": False, "stopWriteProven": False}
                    pending.append((entry, path, None))
        except OSError as exc:
            scan_error = type(exc).__name__

    safe = []
    for entry, path, row in pending:
        try:
            if not parent_ok:
                raise ValueError("attempt parent is not protected")
            if row is None and (not ledger.exists() or ledger_error is not None):
                raise ValueError("unrecorded workspace cannot be distinguished from a drifted registered workspace")
            if not path.is_absolute() or path.parent != attempts:
                raise ValueError("workspace is not an immediate child of the isolated attempt root")
            current = directory_physical_identity(str(path))
            if (not current.get("ok") or current.get("hasReparseAncestor")
                    or os.path.normcase(str(current.get("realPath") or "")) != os.path.normcase(os.path.abspath(path))
                    or not current.get("device") or not current.get("inode")):
                raise ValueError("workspace physical identity is unavailable")
            frozen = (int(current["device"]), int(current["inode"]))
            if row is not None and (os.path.normcase(str(row["target_workspace_real"] or "")) != os.path.normcase(current["realPath"])
                                    or str(row["target_workspace_dev"] or "") != str(frozen[0])
                                    or str(row["target_workspace_ino"] or "") != str(frozen[1])):
                raise ValueError("workspace differs from the frozen ledger identity")
            acl.seal(path, require_no_write_handles=False, expected_root=frozen)
            acl.verify(path, writable=False, expected_root=frozen)
            entry["newWritesRevoked"] = True
            safe.append((entry, path, frozen))
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            entry["error"] = type(exc).__name__
    for entry, path, frozen in safe:
        try:
            acl._check_no_writers(path, expected_root=frozen)
            acl.verify(path, writable=False, expected_root=frozen)
            entry["noOpenWriteHandles"] = True
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            entry["handleCheckError"] = type(exc).__name__
    results = [entry for entry, _, _ in pending]
    complete_scan = ledger.exists() and ledger_error is None and scan_error is None
    return {"worktrees": results, "ledgerPresent": ledger.exists(), "ledgerError": ledger_error, "scanError": scan_error,
            "newWritesRevoked": complete_scan and all(item["newWritesRevoked"] for item in results),
            "writeAccessRevoked": complete_scan and all(item["newWritesRevoked"] and item["noOpenWriteHandles"] for item in results),
            "stopWriteProven": False}


def read_shared_closeout(shared: dict) -> dict:
    """Collect only this test's ledger and independently verify persisted signatures."""
    from trisession.admin_auth import canonical_json, verify_protected_path
    from trisession.intent_signing import verify_receipt
    from trisession.kimiwork_intents import receipt_bytes

    state = Path(shared['state_root'])
    signer = make_shared_signer_descriptor(shared)

    def rows(path, sql, args=()):
        if not verify_protected_path(path, service_sid=shared['service_sid'], private=True, exact_trust=True):
            raise PermissionError('unprotected pilot evidence path')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            return [dict(row) for row in db.execute(sql, args)]

    ledger = state / 'real/hub.sqlite3'
    meta = rows(ledger, 'SELECT deployment_id,ledger_instance_id FROM ledger_meta WHERE id=1')
    if meta != [{'deployment_id': shared['deployment_id'], 'ledger_instance_id': shared['ledger_instance_id']}]:
        raise PermissionError('pilot closeout ledger identity differs')
    tasks = rows(ledger, 'SELECT task_id,acceptance_state FROM tasks')
    proof_counts = {}
    receipts = {}
    roles = ('dsh', 'opencode', 'kimiwork', 'kimicode', 'antigravity')
    for role in roles:
        proof = state / ('proof-' + role + '.sqlite3')
        has_proofs = rows(proof, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='proofs'")
        proof_counts[role] = rows(proof, 'SELECT tool_name,approval_mode,count(*) AS count FROM proofs WHERE used=1 '
                                  'GROUP BY tool_name,approval_mode') if has_proofs else []
        if role not in _VERSIONS:
            continue
        terminal = rows(state / (role + '-intents.sqlite'),
                        'SELECT terminal FROM kwi_intent WHERE terminal IS NOT NULL AND terminal<>\'\'')
        public = shared[role + '_manual']['public_key_hex']
        receipts[role] = {'publicKey': public, 'signed': []}
        for record in terminal:
            envelope = json.loads(record['terminal'])
            if not verify_receipt(public, receipt_bytes(envelope['receipt']), envelope['signature']):
                raise ValueError('terminal pilot receipt signature is invalid')
            receipts[role]['signed'].append(envelope)
    final = None
    if len(tasks) == 1 and tasks[0]['acceptance_state'] == 'accepted':
        accepted = rows(ledger, "SELECT request_id,statement_json FROM final_acceptance_approvals "
                        "WHERE task_id=? AND used=1 AND result_kind='accepted'", (tasks[0]['task_id'],))
        if len(accepted) != 1 or not re.fullmatch(r'final-[a-f0-9]{24}', accepted[0]['request_id']):
            raise ValueError('pilot final acceptance record is invalid')
        path = state.parent / 'signer-output' / ('sign-journal-' + accepted[0]['request_id'] + '.json')
        if not verify_protected_path(path, service_sid=signer['signerSid'], private=True, exact_trust=True):
            raise PermissionError('pilot final signature journal is not protected')
        journal = _strict_phase_json(path.read_bytes())
        statement = json.loads(accepted[0]['statement_json'])
        if (journal.get('statement') != statement or journal.get('state') not in ('signed', 'submitted')
                or not verify_receipt(signer['keyPublic'], canonical_json(statement).encode(), journal.get('signature'))):
            raise ValueError('pilot final signature does not verify against the committed statement')
        final = {'requestId': accepted[0]['request_id'], 'publicKey': signer['keyPublic'],
                 'statement': statement, 'signature': journal['signature']}
    return {'deploymentId': shared['deployment_id'], 'ledgerId': shared['ledger_instance_id'],
            'tasks': tasks, 'usedProofs': proof_counts, 'signedReceipts': receipts, 'finalAcceptance': final,
            'handbacks': rows(ledger, "SELECT task_id,role,attempt_no,receipt_id,content_sha256,artifacts_json FROM receipts "
                              "WHERE kind='handback' AND state='accepted'"),
            'attempts': rows(ledger, 'SELECT role,attempt_no,state,stop_state,write_state,worktree_json FROM attempts')}


def main(argv: list[str] | None = None) -> int:
    """Run one coordinator phase; launcher-controlled switching is separate."""
    os.environ.pop("TRISESSION_ALLOW_REAL_DELIVERY", None)
    parser = argparse.ArgumentParser(description="Isolated six-host bootstrap coordinator")
    parser.add_argument("action", choices=("bootstrap", "shared", "stage-transition", "switch-transition", "recover-transition",
                                           "enroll-bootstrap", "pilot-step", "closeout-seal", "retire-check", "preflight-targets",
                                           "publish-deployment", "seed-base", "publish-tls", "verify-openssl", "inherit-zcode-profile"))
    parser.add_argument("--config-dir", required=True, type=Path)
    parser.add_argument("--step-json", default="")
    parser.add_argument("--step-file", type=Path)
    parser.add_argument("--service-sid", default="")
    parser.add_argument("--project-bundle", type=Path)
    parser.add_argument("--project-commit", default="")
    args = parser.parse_args(argv)
    def step_request() -> dict:
        if args.step_file is not None:
            if args.step_json or not args.step_file.is_absolute():
                raise ValueError('pilot request source is invalid')
            return _strict_phase_json(_read_initial_phase_input(args.step_file))
        return _strict_phase_json(args.step_json.encode('utf-8'))
    if args.action == 'preflight-targets':
        request = step_request()
        result = preflight_targets_to_protected_file(request, args.config_dir / 'preflight-targets.json')
        print(json.dumps(result))
        return 0
    if args.action == 'publish-deployment':
        request = step_request()
        if args.config_dir.name != 'private':
            raise ValueError('shared configuration directory is invalid')
        result = publish_prepared_shared(request, root=args.config_dir.parent)
        print(json.dumps(result))
        return 0
    if args.action == 'seed-base':
        if args.config_dir.name != 'private':
            raise ValueError('shared configuration directory is invalid')
        result = prepare_shared_base(args.config_dir.parent, args.service_sid, project_bundle=args.project_bundle,
                                     project_commit=args.project_commit)
        print(json.dumps(result))
        return 0
    if args.action == 'publish-tls':
        request = step_request()
        if set(request) != {'prep', 'desktop_sid', 'service_sid'} or args.config_dir.name != 'private':
            raise ValueError('DSH TLS publication request is invalid')
        result = publish_dsh_tls(args.config_dir.parent, Path(request['prep']),
                                 desktop_sid=request['desktop_sid'], service_sid=request['service_sid'])
        print(json.dumps(result))
        return 0
    if args.action == 'verify-openssl':
        from trisession.admin_auth import (_MODIFY_RIGHTS, _REPLACE_CHILD_RIGHTS, _path_access_is_protected,
                                         _WINDOWS_INSTALLER_ANCESTOR, get_current_windows_token_identity,
                                         read_path_security_info, verify_protected_path)
        token = get_current_windows_token_identity()
        directory = Path('C:/Program Files/Git/usr/bin')
        files = ('openssl.exe', 'msys-2.0.dll', 'msys-crypto-3.dll', 'msys-ssl-3.dll')
        roots = {'S-1-5-18', 'S-1-5-32-544', _WINDOWS_INSTALLER_ANCESTOR}
        info = read_path_security_info(directory)
        if (not token.identity_complete or token.integrity_level != 'High' or token.elevated is not True
                or not info['isDir'] or info['isReparse'] or info['reparseAncestors']
                or not _path_access_is_protected(directory, roots, _MODIFY_RIGHTS | _REPLACE_CHILD_RIGHTS)
                or not all(verify_protected_path(directory / f) for f in files)):
            raise PermissionError('OpenSSL installation path or ACL was not verified')
        print(json.dumps({'ok': True}))
        return 0
    from trisession.admin_auth import get_current_windows_token_identity, verify_protected_path
    caller = get_current_windows_token_identity()
    config_dir = args.config_dir
    root = config_dir.parent
    profile = _SHARED_ROOT_RE.fullmatch(root.name)
    if args.action == 'inherit-zcode-profile':
        from trisession.zcode_profile_upgrade import inherit

        if (not profile or profile[1] != "Prod" or not is_allowed_protected_data_root(root.parent)
                or config_dir.name != "private" or not caller.identity_complete
                or caller.integrity_level != "High" or caller.elevated is not True
                or caller.is_admin is not True or caller.ui_access is not False
                or not caller.user_sid or not isinstance(caller.session_id, int) or caller.session_id < 1):
            raise PermissionError("credential inheritance requires the original elevated desktop")
        print(json.dumps({"ok": True, "inherited": inherit(allowed_protected_data_roots(), root, caller.user_sid)}))
        return 0
    if args.action in ('stage-transition', 'switch-transition', 'recover-transition', 'enroll-bootstrap',
                       'pilot-step', 'closeout-seal', 'retire-check'):
        if (not config_dir.is_absolute() or config_dir.name != 'private'
                or not is_allowed_protected_data_root(root.parent)
                or not profile
                or not caller.identity_complete or caller.source != 'windows_process_token'
                or caller.integrity_level != 'High' or caller.elevated is not True
                or caller.is_admin is not True or caller.admin_group_enabled is not True
                or caller.admin_group_deny_only is not False or caller.ui_access is not False):
            raise PermissionError('phase transition entry requires the registered elevated desktop')
        shared_input = config_dir / 'deployment.shared.input.json'
        raw = _read_initial_phase_input(shared_input)
        shared = _strict_phase_json(raw)
        sid = shared.get('service_sid', '')
        if (not _SID.fullmatch(str(sid)) or _read_protected_phase_file(shared_input, sid) != raw
                or shared.get('deployment_id') != f'DEP-SIX-{profile[1].upper()}-{profile[2]}'
                or os.path.normcase(os.path.abspath(str(shared.get('protected_config_root') or '')))
                != os.path.normcase(os.path.abspath(config_dir))
                or shared.get('approval_client_sid') != caller.user_sid):
            raise PermissionError('phase transition input is not protected or does not match the desktop')
        if args.action in ('stage-transition', 'enroll-bootstrap', 'switch-transition', 'recover-transition'):
            bootstrap_path = config_dir / ('deployment.json' if args.action in ('stage-transition', 'enroll-bootstrap')
                                           else 'deployment.bootstrap.recovery.json')
            bootstrap = _strict_phase_json(_read_protected_phase_file(bootstrap_path, sid))
        if args.action == 'stage-transition':
            stage_phase_transition(bootstrap, shared, elevated_desktop_sid=caller.user_sid,
                                   config_dir=config_dir, shared_input=shared_input)
            result = 'staged'
        elif args.action == 'switch-transition':
            switch_shared_policy(bootstrap, shared, elevated_desktop_sid=caller.user_sid,
                                 config_dir=config_dir, staged_path=config_dir / 'deployment.shared.staged.json')
            result = 'committed'
        elif args.action == 'recover-transition':
            result = recover_phase_transition(bootstrap, shared, elevated_desktop_sid=caller.user_sid,
                                              config_dir=config_dir)
        elif args.action == 'enroll-bootstrap':
            result = enroll_bootstrap_root(shared, bootstrap, elevated_desktop_sid=caller.user_sid)
        elif args.action == 'retire-check':
            _verify_no_queued_retirement(shared)
            result = {'retirementQueueClear': True}
        elif args.action == 'pilot-step':
            from trisession.admin_auth import call_admin_pipe
            request = step_request()
            if (set(request) != {'op', 'step_id', 'task_id', 'action', 'payload'}
                    or request['op'] != 'shared_pilot_step'):
                raise ValueError('pilot step request is invalid')
            result = call_admin_pipe(shared['coordinator_pipe'], request, timeout_sec=30,
                                     expected_server_sid=sid, expected_server_mode='token_user',
                                     require_server_identity=True)
            if not result.get('ok'):
                raise RuntimeError('shared pilot step rejected: ' + str(result.get('code') or result.get('state')))
        else:
            from trisession.admin_auth import AdminPipeServer
            from trisession.lifecycle import transition_lifecycle
            with transition_lifecycle(shared, config_dir, desktop_sid=caller.user_sid,
                                      desktop_session=_transition_desktop_session(shared)):
                sentinel = AdminPipeServer(shared['coordinator_pipe'],
                    lambda _req, _caller: {'ok': False, 'code': 'closeout_in_progress'},
                    allowed_sids=[caller.user_sid], owner_sid='S-1-5-32-544')
                try:
                    sentinel.start()
                    _require_transition_sentinel(sentinel)
                    result = _seal_shared_worktrees_after_stopped(shared)
                    try:
                        result['ledgerEvidence'] = read_shared_closeout(shared)
                    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
                        result['ledgerEvidenceError'] = type(exc).__name__
                finally:
                    _stop_transition_sentinel(sentinel)
        print(json.dumps({'ok': True, 'state': result}))
        return 0
    from trisession.admin_auth import matches_service_worker_identity

    if (not config_dir.is_absolute() or config_dir.name != "private"
            or not is_allowed_protected_data_root(root.parent)
            or not profile
            or not matches_service_worker_identity(caller, caller.user_sid, production=profile[1] == "Prod")
            or not verify_protected_path(config_dir / "deployment.json", service_sid=caller.user_sid,
                                         private=True, exact_trust=True)):
        raise PermissionError("coordinator entry identity or protected path is invalid")
    bootstrap = json.loads((config_dir / "deployment.json").read_text(encoding="utf-8"))
    if (bootstrap.get("service_sid") != caller.user_sid
            or bootstrap.get("deployment_id") != f"DEP-SIX-{profile[1].upper()}-{profile[2]}"
            or os.path.normcase(os.path.abspath(str(bootstrap.get("state_root") or "")))
            != os.path.normcase(os.path.abspath(root / f"six-{profile[1].lower()}-{profile[2]}"))):
        raise PermissionError("coordinator entry deployment does not match its isolated root")
    if args.action == "bootstrap":
        return run_bootstrap_coordinator(bootstrap, config_dir=config_dir)
    return run_shared_coordinator(bootstrap, config_dir=config_dir)


if __name__ == "__main__":
    raise SystemExit(main())
