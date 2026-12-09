"""Coordinator side of the registered desktop CLI broker."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import json
import math
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time
import unicodedata

from .approval import require_medium_dsh
from .core import DomainError, EXIT_BLOCKED, canonical, digest, utcnow
from .kimiwork_intents import IntentError
from .mcp_server import EndpointError
from .shared_task_start import _binding_fresh, _require_approved_plan, enabled

ROLES = ("antigravity", "kimicode")
OPTIONAL_ROLES = ("dsh", "opencode", "codex")
ALL_ROLES = ROLES + OPTIONAL_ROLES
EXTRA_OPTIONAL_CLI_ROLES = ("zcode",)
SUPPORTED_CLI_ROLES = ALL_ROLES + EXTRA_OPTIONAL_CLI_ROLES
RUN_TIMEOUT = 1800
IDLE_WAIT_SECONDS = 5
RUNNER_FRESH_SECONDS = 15
RUNNER_INSTANCE_GRACE_SECONDS = 15.0
RUNNER_HEARTBEAT_STALE_SECONDS = 180.0
MODEL_CATALOG_TTL = 75
DSH_SANDBOX_COOLDOWN_SECONDS = 1800
DSH_SANDBOX_DEGRADED = "dsh_windows_sandbox_degraded"
HEX = re.compile(r"[a-f0-9]{64}")
RUNNER_INSTANCE_ID_RE = re.compile(r"^[a-f0-9]{32}$")
OUTCOMES = ("completed", "timed_out", "stalled", "zero_progress_stalled", "cancelled", "output_limit", "cli_failed", "launch_failed")


def set_event_callback(service, callback) -> None:
    """Register an optional structured status event callback (e.g. BE-02 bus)."""
    service._headless_event_callback = callback


def _emit_event(service, *, task_id: str, role: str, kind: str, text: str, meta: dict | None = None) -> None:
    callback = getattr(service, "__dict__", {}).get("_headless_event_callback")
    if not callable(callback):
        return
    event = {
        "taskId": str(task_id or ""),
        "senderRole": str(role or ""),
        "kind": str(kind or "worker_progress"),
        "text": str(text or ""),
        "meta": dict(meta or {}),
    }
    try:
        callback(event)
    except Exception:
        pass


def build_zero_context_handoff(task: dict, branch: dict, attempt: dict, write_paths=()) -> dict:
    """Build a 5-part zero-context handoff packet for fresh CLI worker launches."""
    task_id = str(task.get("task_id") or attempt.get("task_id") or "")
    role = str(attempt.get("role") or branch.get("role") or "")
    title = str(task.get("title") or "")
    scope = str(task.get("scope") or "")
    task_role = str(branch.get("task_role") or "")
    workspace = str(attempt.get("target_workspace") or "")
    sections = [
        {"key": "goal", "title": "目标",
         "items": [f"执行 {task_id} ({title}) 的 {role} 分支：{task_role or scope}".strip()]},
        {"key": "files", "title": "相关文件",
         "items": [f"隔离工作树：{workspace}"] if workspace else ["仅限当前分配的隔离工作树"]},
        {"key": "progress", "title": "已完成进展",
         "items": [f"attempt={attempt.get('attempt_no', '1')}", "零上下文全新 CLI 启动，不继承桌面历史会话"]},
        {"key": "constraints", "title": "真实约束",
         "items": ["只修改当前工作树内文件，禁止 git commit/push 或修改主仓。",
                   "非交互直接执行，不向用户提问澄清。",
                   *([f"只允许修改以下已批准相对路径，整单标题、目标和背景不能扩大本分支写域：{'、'.join(write_paths)}"]
                     if write_paths else [])]},
        {"key": "decisions", "title": "已定决策",
         "items": ["交回由协调器托管封装并封存工作树。", f"任务范围：{scope}" if scope else "按派工单范围执行"]},
    ]
    return {"kind": "handoff", "taskId": task_id, "role": role, "zeroContext": True, "sections": sections}


def zcode_registered(service) -> bool:
    return (getattr(service, "_production_mode", False)
            and "zcode" in getattr(service, "_headless_runner_roles", ())
            and bool(getattr(service, "_headless_zcode_pin", None)))


def zcode_endpoint(deployment, pin):
    """The registered session key identifies this pinned CLI, not a desktop conversation."""
    parent = Path(deployment["attempt_worktree"]["worktree_parent"])
    return {
        "endpointId": "zcode", "hostType": "zcode", "sessionKey": "zcode",
        "sessionId": "zcode-cli-" + digest([deployment["deployment_id"], pin])[:32],
        "host": "zcode-cli", "workspace": str(parent), "account": "teamup-cli",
        "roots": [str(parent)], "allowedClientSids": [deployment["dsh_medium_client_sid"]],
        "proofDb": str(Path(deployment["state_root"]) / "proof-zcode.sqlite3"),
    }


def read_registration(deployment, config_dir, *, include_cli_pins=False):
    from .admin_auth import verify_protected_path

    path = Path(config_dir) / "headless-runner.json"
    if not path.exists():
        return (None, (), None, {}, False) if include_cli_pins else (None, (), None)
    if (deployment.get("production_mode") is not True
            or not verify_protected_path(path, service_sid=deployment["service_sid"], private=True, exact_trust=True)):
        raise PermissionError("headless runner registration is unverified")
    record = json.loads(path.read_bytes())
    if (not isinstance(record, dict) or not {"credentialSha256"} <= record.keys() <= {"credentialSha256", "roles", "zcodePin", "cliPins"}
            or not isinstance(record["credentialSha256"], str) or not HEX.fullmatch(record["credentialSha256"])):
        raise ValueError("headless runner registration is invalid")
    roles = ROLES
    if "roles" in record:
        raw_roles = record["roles"]
        if (not isinstance(raw_roles, list) or any(not isinstance(item, str) for item in raw_roles)
                or len(raw_roles) != len(set(raw_roles))
                or not set(ROLES) <= set(raw_roles) <= set(SUPPORTED_CLI_ROLES)):
            raise ValueError("headless runner roles are invalid")
        roles = tuple(item for item in SUPPORTED_CLI_ROLES if item in raw_roles)
    pin = record.get("zcodePin")
    if ("zcode" in roles) != ("zcodePin" in record):
        raise ValueError("Z-Code enrollment must include its CLI pins")
    if "zcode" in roles:
        if isinstance(pin, dict) and "providerSha256" not in pin:
            raise ValueError("Legacy Z-Code enrollment lacks providerSha256; re-enroll with the vendor config pin")
        if (not isinstance(pin, dict) or set(pin) != {"path", "sha256", "entrySha256", "providerSha256", "version"}
                or not all(isinstance(value, str) for value in pin.values())
                or not Path(pin["path"]).is_absolute() or Path(pin["path"]).name.casefold() != "zcode.exe"
                or not all(HEX.fullmatch(pin[key]) for key in ("sha256", "entrySha256", "providerSha256"))
                or not 0 < len(pin["version"]) <= 64):
            raise ValueError("Z-Code CLI enrollment is invalid")
        endpoint_path = path.parent / "mcp" / "zcode.json"
        if (not verify_protected_path(endpoint_path, service_sid=deployment["service_sid"], private=True, exact_trust=True)
                or json.loads(endpoint_path.read_bytes()) != zcode_endpoint(deployment, pin)):
            raise PermissionError("Z-Code CLI endpoint differs from its protected enrollment")
    if include_cli_pins:
        from .cli_repin import _pin

        raw_pins = record.get("cliPins", {"zcode": pin} if pin else {})
        if not isinstance(raw_pins, dict) or not raw_pins.keys() <= ({"dsh", "zcode"} & set(roles)):
            raise ValueError("headless repin enrollment is invalid")
        pins = {role: _pin(role, value) for role, value in raw_pins.items()}
        if "zcode" in pins and pins["zcode"] != pin:
            raise ValueError("Z-Code enrollment and repin base differ")
        return record["credentialSha256"], roles, pin, pins, "cliPins" in record
    return record["credentialSha256"], roles, pin


def initialize(service, deployment, config_dir):
    credential_sha, roles, pin, pins, require_cli_identity = read_registration(deployment, config_dir, include_cli_pins=True)
    if credential_sha is None:
        return
    issuer = ((deployment or {}).get("trusted_issuers") or {}).get("shared-setup") or {}
    issuer_key = issuer.get("key_material")
    if isinstance(issuer_key, str) and issuer_key:
        service._headless_internal_secret = hashlib.sha256(
            ("headless-internal:" + issuer_key).encode("utf-8")
        ).hexdigest()
    elif not getattr(service, "_headless_internal_secret", ""):
        service._headless_internal_secret = secrets.token_hex(32)
    service._headless_runner_credential_sha = credential_sha
    service._headless_runner_roles = roles
    service._headless_zcode_pin = pin
    service._headless_installed_pins = pins
    service._headless_require_cli_identity = require_cli_identity
    service._headless_runner_live = {}
    service._headless_model_catalogs = {}
    service._headless_cli_identities = {}
    service._headless_salvage_callers = {}


def runner_online(service, role):
    heartbeat = getattr(service, "_headless_runner_live", {}).get(role, -float("inf"))
    return time.monotonic() - heartbeat <= RUNNER_FRESH_SECONDS


def registered_models(service, role):
    """Models advertised from the registered desktop profile, never the service account profile."""
    item = getattr(service, "_headless_model_catalogs", {}).get(role)
    if item and time.monotonic() - item[0] < MODEL_CATALOG_TTL:
        return item[1]
    return frozenset()


def registered_model_efforts(service, role):
    item = getattr(service, "_headless_model_catalogs", {}).get(role)
    if item and len(item) >= 3 and time.monotonic() - item[0] < MODEL_CATALOG_TTL:
        return item[2]
    return {}


def registered_zcode_selection_digest(service):
    item = getattr(service, "_headless_model_catalogs", {}).get("zcode")
    return item[3] if item and len(item) == 4 and time.monotonic() - item[0] < MODEL_CATALOG_TTL else None


def cli_identity_is_valid(identity):
    from .ops_engine import cli_version_label

    return (isinstance(identity, dict)
            and set(identity) == {"cliSha256", "cliVersion", "trustMode", "cliIdentityDigest"}
            and all(isinstance(identity[key], str) and HEX.fullmatch(identity[key])
                    for key in ("cliSha256", "cliIdentityDigest"))
            and bool(cli_version_label(identity["cliVersion"]))
            and identity["trustMode"] in ("pinned_sha256", "authenticode_publisher", "re_pinned_high_il"))


def registered_cli_identity(service, role):
    item = getattr(service, "_headless_cli_identities", {}).get(role)
    if item and time.monotonic() - item[0] < MODEL_CATALOG_TTL:
        return dict(item[1])
    return None


def dsh_sandbox_degraded(service, identity=None):
    failure = getattr(service, "_dsh_sandbox_failure", None)
    current = identity if identity is not None else registered_cli_identity(service, "dsh")
    return bool(failure and current and (current["cliSha256"], current["cliVersion"]) == failure[0]
                and time.monotonic() < failure[1])


def dsh_sandbox_status(service, role):
    return ({"sandboxDegraded": True, "degradedReason": DSH_SANDBOX_DEGRADED}
            if role == "dsh" and dsh_sandbox_degraded(service) else {})


def _remember_dsh_sandbox_failure(service, role, lease, result, code):
    # Only an authenticated DSH receipt bound to the granted CLI identity can trip this cooldown.
    identity = result.get("cliIdentity")
    if (role == "dsh" and getattr(service, "_production_mode", False)
            and code == "headless_sandbox_failed"
            and result.get("dshSandboxAclFailed") is True
            and cli_identity_is_valid(identity)
            and identity == lease.get("cliIdentity")):
        service._dsh_sandbox_failure = (
            (identity["cliSha256"], identity["cliVersion"]),
            time.monotonic() + DSH_SANDBOX_COOLDOWN_SECONDS,
        )


def _remember_models(service, role, catalog, efforts=None, selection_digest=None):
    if catalog or role == "zcode" and catalog is not None:
        if not hasattr(service, "_headless_model_catalogs"):
            service._headless_model_catalogs = {}
        service._headless_model_catalogs[role] = time.monotonic(), catalog, efforts or {}, selection_digest


def _remember_runner_report(service, role, observation, *, advertised, observed_at):
    service._headless_runner_live[role] = time.monotonic()
    if advertised:
        identities = service._headless_cli_identities
        prior = identities.get(role)
        if prior and prior[1] != observation:
            getattr(service, "_headless_model_catalogs", {}).pop(role, None)
        if observation is None:
            identities.pop(role, None)
        else:
            identities[role] = observed_at, dict(observation)


def public_runner_states(service):
    return {role: "sleeping" for role in getattr(service, "_headless_runner_roles", ())
            if runner_online(service, role)}


def _lease(attempt):
    value = json.loads(attempt.get("native_delivery_json") or "{}")
    return value if isinstance(value, dict) and value.get("source") == "headless_cli_job" else {}


def _lease_remaining_sec(lease: dict) -> float:
    deadline = lease.get("deadline")
    if not isinstance(deadline, (int, float)) or isinstance(deadline, bool):
        return -1.0
    val = float(deadline)
    if not math.isfinite(val):
        return -1.0
    return val - time.time()


def _require_lease_active(lease: dict) -> tuple[float, float]:
    rem = _lease_remaining_sec(lease)
    if rem <= 0.0:
        raise DomainError(
            "headless_result_overdue",
            "无头执行租约已过期，拒绝交回并保持封存",
            exit_code=EXIT_BLOCKED,
        )
    return time.monotonic() + rem, float(lease["deadline"])


def _is_headless(attempt):
    return json.loads(attempt.get("worktree_json") or "{}").get("execution_origin") == "headless_cli"


_RESULT_REASONS = {
    "completed": {"completed"},
    "timed_out": {"timed_out"},
    "stalled": {"stalled"},
    "zero_progress_stalled": {"zero_progress_stalled"},
    "cancelled": {"cancelled"},
    "output_limit": {"output_limit"},
    "cli_failed": {
        "cli_exit",
        "output_parse",
        "tool_permission_denied",
        "sandbox_failed",
        "verify_hook_failed",
        "verify_hook_timeout",
        "verify_hook_config_invalid",
        "readonly_mount_tampered",
    },
    "launch_failed": {"worktree_identity", "cli_pin", "prompt_invalid", "spawn_error", "launch_failed",
                      "bad_model_override", "bad_effort_override"},
}


def _result_valid(result):
    if not isinstance(result, dict):
        return False
    required = {"outcome", "exitCode", "outputSha256", "sessionSha256"}
    verify_fields = {
        "verifyConfigSha256", "verifyPassedCount", "verifyRequiredPassed",
        "verifyRunId", "verifyWorktreeSha256",
    }
    telemetry_fields = {"reworkTurns", "sessionReusedCount", "sessionResetCount", "contextRatioMilli", "runtimeMs"}
    observed = {"toolPermissionDeniedObserved", "sandboxFailureObserved"}
    optional = {"reasonCode", "win32Error", "actualModel", "cliIdentity", "finalSummary"} | observed
    optional |= verify_fields | telemetry_fields | {"verifyFailure", "salvagedAfterTimeout", "dshSandboxAclFailed"}
    if not required <= result.keys() <= required | optional:
        return False
    if "cliIdentity" in result and not cli_identity_is_valid(result["cliIdentity"]):
        return False
    outcome, code = result["outcome"], result["exitCode"]
    diagnostic_allowed = (outcome == "completed" or outcome == "cli_failed"
                          and result.get("reasonCode") in ("verify_hook_failed", "verify_hook_timeout"))
    if any(not diagnostic_allowed or result[key] is not True for key in observed & result.keys()):
        return False
    if "dshSandboxAclFailed" in result and (
            result["dshSandboxAclFailed"] is not True or not (
                outcome == "cli_failed" and result.get("reasonCode") == "sandbox_failed"
                or diagnostic_allowed and result.get("sandboxFailureObserved") is True)):
        return False
    if "actualModel" in result:
        from .model_probe import validate_model_override
        from .readable_diff import redact_secrets_only
        try:
            validate_model_override(result["actualModel"])
        except ValueError:
            return False
        if outcome != "completed" or redact_secrets_only(result["actualModel"]) != result["actualModel"]:
            return False
    if "finalSummary" in result:
        from .readable_diff import redact_secrets_only
        fs = result["finalSummary"]
        if (outcome != "completed" or not isinstance(fs, str) or fs != fs.strip()
                or not 0 < len(fs) <= 240
                or any(unicodedata.category(ch).startswith("C") for ch in fs)
                or redact_secrets_only(fs) != fs):
            return False
    if (not isinstance(outcome, str) or outcome not in OUTCOMES
            or type(code) is not int or not 0 <= code < 2**32
            or not isinstance(result["outputSha256"], str) or not HEX.fullmatch(result["outputSha256"])
            or not isinstance(result["sessionSha256"], str)):
        return False
    native = result["sessionSha256"]
    reason = result.get("reasonCode")
    if "reasonCode" in result and (not isinstance(reason, str) or reason not in _RESULT_REASONS[outcome]):
        return False
    if "win32Error" in result and (outcome != "launch_failed" or "reasonCode" not in result
            or type(result["win32Error"]) is not int or not 0 < result["win32Error"] < 2**32):
        return False
    present_verify = verify_fields & set(result)
    if present_verify:
        if present_verify != verify_fields or outcome != "completed":
            return False
        vsha = result["verifyConfigSha256"]
        vcnt = result["verifyPassedCount"]
        vreq = result["verifyRequiredPassed"]
        vrun = result["verifyRunId"]
        vwts = result["verifyWorktreeSha256"]
        if (not isinstance(vsha, str) or not HEX.fullmatch(vsha)
                or not isinstance(vrun, str) or not HEX.fullmatch(vrun)
                or not isinstance(vwts, str) or not HEX.fullmatch(vwts)
                or type(vcnt) is not int or type(vreq) is not int
                or not (0 <= vreq <= vcnt <= 32)):
            return False
    if "verifyFailure" in result:
        from .verify_hooks import valid_verify_failure

        failed_verification = outcome == "cli_failed" and reason in ("verify_hook_failed", "verify_hook_timeout")
        if (not (failed_verification or outcome == "timed_out")
                or not valid_verify_failure(result["verifyFailure"])):
            return False
    if "salvagedAfterTimeout" in result and (
            result["salvagedAfterTimeout"] is not True or outcome != "completed" or present_verify != verify_fields):
        return False
    telemetry_bounds = {
        "reworkTurns": (1, 4),
        "sessionReusedCount": (0, 3),
        "sessionResetCount": (0, 3),
        "contextRatioMilli": (0, 1000),
        "runtimeMs": (0, 3600000),
    }
    for tk, (lo, hi) in telemetry_bounds.items():
        if tk in result:
            tv = result[tk]
            if type(tv) is not int or not lo <= tv <= hi:
                return False
    if outcome == "completed":
        return code == 0 and HEX.fullmatch(native) is not None
    zero_exit_reasons = ("output_parse", "verify_hook_failed", "verify_hook_timeout", "verify_hook_config_invalid", "readonly_mount_tampered")
    return native == "" and (reason != "cli_exit" or code != 0) and (reason not in zero_exit_reasons or code == 0)


def _result_diagnostic(result):
    reason = result.get("reasonCode", result["outcome"])
    if reason in ("verify_hook_failed", "verify_hook_timeout", "verify_hook_config_invalid", "readonly_mount_tampered"):
        code = reason
    elif reason == "cli_exit":
        code = f"headless_cli_exit_{result['exitCode']}"
    else:
        code = "headless_" + reason
    return {"reasonCode": code,
            **({"win32Error": result["win32Error"]} if "win32Error" in result else {}),
            **({"verifyFailure": result["verifyFailure"]} if "verifyFailure" in result else {})}


_PUBLIC_DIAGNOSTIC_CODES = frozenset(
    {"headless_" + reason for reasons in _RESULT_REASONS.values() for reason in reasons if reason != "completed"}
    | {"headless_claim_unverified", "headless_seal_unverified", "headless_diff_unverified",
       "headless_no_project_changes", "headless_write_scope_mismatch",
       "headless_handback_unverified", "headless_result_overdue", "headless_launch_failed",
       "headless_cli_failed", "headless_coordinator_interrupted", "headless_interrupted_hold",
       "headless_runner_interrupted", "pool_card_retry_requested", "upstream_dependency_failed",
       "verify_hook_failed", "verify_hook_config_invalid", "verify_hook_timeout", "readonly_mount_tampered"}
    | {f"{role}_headless_{suffix}" for role in SUPPORTED_CLI_ROLES for suffix in ("bridge_unavailable", "dispatch_unverified")}
)


def public_reason(code):
    return isinstance(code, str) and (
        code in _PUBLIC_DIAGNOSTIC_CODES or bool(re.fullmatch(r"headless_cli_exit_[1-9][0-9]{0,9}", code))
    )


def public_diagnostic(role, blocker, delivery):
    if role not in SUPPORTED_CLI_ROLES or not public_reason(blocker):
        return None
    diagnostic = {"reasonCode": blocker}
    saved = delivery.get("diagnostic")
    if isinstance(saved, dict) and saved.get("reasonCode") == blocker:
        error = saved.get("win32Error")
        if type(error) is int and 0 < error < 2**32:
            diagnostic["win32Error"] = error
    return diagnostic


def require_completed(attempt):
    lease = _lease(attempt)
    result = lease.get("result")
    if (not _is_headless(attempt) or lease.get("state") != "finished" or not _result_valid(result)
            or result["outcome"] != "completed" or not isinstance(lease.get("run"), str)
            or not HEX.fullmatch(lease["run"]) or not isinstance(lease.get("pathsSha256"), str)
            or not HEX.fullmatch(lease["pathsSha256"])):
        raise DomainError("headless_result_unverified", "无头运行回执未核实", exit_code=EXIT_BLOCKED)


def pin_material(attempt):
    require_completed(attempt)
    lease = _lease(attempt)
    return "teamup-headless-" + lease["run"][:20] + ".json", lease["pathsSha256"]


def _record(service, attempt, lease, event):
    current = dict(attempt, native_delivery_json=canonical(lease), updated_at=utcnow())
    service._record(event, rows={"attempts": current}, task_id=attempt["task_id"], role=attempt["role"],
                    actor=attempt["role"], consume_proof=False)
    return current


def _run_tool(service, runtime, server, attempt, lease, tool, args):
    queue = service._approval_queue
    credentials = runtime.credentials()
    runtime._register_initial_connection(server)
    call_id = f"cli-{lease['run']}-{tool}"
    ticket = queue.request(server, tool=tool, args=args, call_id=call_id,
                           hook_evidence="headless_job", **credentials)
    intent = queue.intents.get(ticket.get("requestId"))
    if ticket.get("state") != "approved" or not intent or not intent.policy_preauthorized:
        raise DomainError("headless_scope_unverified", "无头执行授权未核实", exit_code=EXIT_BLOCKED)

    @contextmanager
    def guard(current):
        frozen = service.attempt(attempt["task_id"], attempt["role"], 1)
        saved = _lease(frozen) if frozen else {}
        if (not frozen or not _is_headless(frozen) or saved != lease
                or current.call_id != call_id or current.card["attempt"] != 1):
            raise ValueError("headless lease changed")
        if ("deadline" in saved or "desktopSession" in saved) and _lease_remaining_sec(saved) <= 0.0:
            raise DomainError("headless_result_overdue", "无头执行租约已过期，拒绝落账", exit_code=EXIT_BLOCKED)
        yield

    intent.durable_link_guard = guard
    queue.issue(intent)
    reply = server.call(tool, args, proof_nonce=intent.nonce, approval_request_id=intent.request_id, **credentials)
    stored = queue.stored_proof(server, intent.request_id, intent.connection_id, intent.card["bindingGeneration"])
    if reply.get("isError") or not stored or not stored[5]:
        intent.state = "needs_verification"
        raise DomainError((reply.get("_meta") or {}).get("errorCode") or "headless_proof_uncommitted", "无头调用结果未落账", exit_code=EXIT_BLOCKED)
    intent.state = "committed"
    return reply["structuredContent"]


def _active(service, deployment, attempt):
    task_id, role = attempt["task_id"], attempt["role"]
    branch = service.branch(task_id, role)
    if branch["current_attempt"] != "1" or service.branch_pause_reason(branch):
        return False
    with service.store.connect() as conn:
        roles, mode = _require_approved_plan(conn, service, deployment, task_id)
    return role in roles and mode != "strict"


def _hold_finalized_lease(service, attempt, lease):
    """Finish a conservative hold after the runner result was already committed."""
    code = (lease.get("diagnostic") or {}).get("reasonCode")
    if lease["state"] == "finished":
        service._reconcile_uncommitted_headless_worktree(attempt)
    if not public_reason(code):
        code = "headless_interrupted_hold"
        attempt = _record(service, attempt, {**lease, "diagnostic": {"reasonCode": code}},
                          "headless.hold_recovered")
    service._hold_manual_worktree(attempt, reason_code=code)
    return code


def _heartbeats(service) -> dict[str, float]:
    table = getattr(service, "_headless_run_heartbeats", None)
    if not isinstance(table, dict):
        table = {}
        service._headless_run_heartbeats = table
    return table


def _touch_heartbeat(service, run_id: str) -> None:
    if isinstance(run_id, str) and run_id:
        _heartbeats(service)[run_id] = time.monotonic()


_LIVE_PROGRESS_MAX_ENTRIES = 64
_WIN_PATH_RE = re.compile(r"(?i)(?<![a-z0-9])(?:[a-z]:[\\/]|\\\\)[^\s\"'`<>|]+")
_INTERNAL_ID_RE = re.compile(r"\b(?:T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}|[a-f0-9]{40,64})\b", re.I)


def _live_progress_table(service) -> dict[str, dict[str, Any]]:
    table = getattr(service, "_headless_live_progress", None)
    if not isinstance(table, dict):
        table = {}
        service._headless_live_progress = table
    return table


def clear_live_progress(service, run_id: str | None) -> None:
    if isinstance(run_id, str) and run_id:
        table = getattr(service, "_headless_live_progress", None)
        if isinstance(table, dict):
            table.pop(run_id, None)


def _clean_progress_text(value: str, *, max_chars: int) -> str:
    from .readable_diff import redact_secrets_only

    # Pre-cap raw text before regex/redaction (prevents lock-hold CPU DoS),
    # then REDACT FIRST and truncate AFTER so boundary-straddling secrets never leak.
    bounded = value[:2048]
    single = re.sub(r"[\r\n\t]+", " ", bounded)
    single = "".join(ch if ch >= " " else " " for ch in single)
    redacted = redact_secrets_only(single)
    redacted = _WIN_PATH_RE.sub("[本机路径]", redacted)
    redacted = _INTERNAL_ID_RE.sub("[REF]", redacted)
    redacted = re.sub(r" {2,}", " ", redacted).strip()
    if len(redacted) > max_chars:
        return redacted[: max_chars - 1].rstrip() + "…"
    return redacted


def _sanitize_live_progress(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    allowed = {"elapsedSec", "cpuSeconds", "outputBytes", "fsChanges", "lastActivityAt", "lastTool", "tailLines", "zeroProgressWarning"}
    if not set(raw) <= allowed:
        return None
    out: dict[str, Any] = {}
    if type(raw.get("zeroProgressWarning")) is bool:
        out["zeroProgressWarning"] = raw["zeroProgressWarning"]
    for key in ("elapsedSec", "cpuSeconds"):
        val = raw.get(key)
        if type(val) in (int, float) and math.isfinite(float(val)) and 0.0 <= float(val) <= 86400.0:
            out[key] = round(float(val), 2)
    for key, cap in (("outputBytes", 64 * 1024 * 1024), ("fsChanges", 10_000_000), ("lastActivityAt", 10**14)):
        val = raw.get(key)
        if type(val) is int and 0 <= val <= cap:
            out[key] = val
    last_tool = raw.get("lastTool")
    if isinstance(last_tool, str) and last_tool.strip():
        clean_tool = _clean_progress_text(last_tool, max_chars=120)
        if clean_tool:
            out["lastTool"] = clean_tool
    tail = raw.get("tailLines")
    if isinstance(tail, list):
        cleaned_lines = []
        for line in tail[-10:]:
            if not isinstance(line, str):
                continue
            item = _clean_progress_text(line, max_chars=160)
            if item:
                cleaned_lines.append(item)
        out["tailLines"] = cleaned_lines
    return out or None


def _store_live_progress(service, run_id: str, progress: dict[str, Any]) -> None:
    table = _live_progress_table(service)
    if run_id in table:
        table.pop(run_id, None)
    table[run_id] = progress
    while len(table) > _LIVE_PROGRESS_MAX_ENTRIES:
        oldest = next(iter(table))
        table.pop(oldest, None)


def public_live_progress(service) -> dict[str, dict[str, Any]]:
    """Return a shallow copy of current sanitized per-run live progress snapshots."""
    table = getattr(service, "_headless_live_progress", None)
    if not isinstance(table, dict):
        return {}
    return {run_id: dict(info) for run_id, info in table.items() if isinstance(info, dict)}


def reclaim_orphaned_leases(
    service,
    deployment: dict[str, Any] | None = None,
    *,
    role: str | None = None,
    runner_instance_id: str | None = None,
    desktop_session: int | None = None,
) -> int:
    """Safely reclaim pool leases whose heartbeating runner died or restarted.

    Never reclaims unless acl.seal + acl.verify(require_no_write_handles=True)
    proves zero open writers on the old worktree.
    """
    from . import pool_runtime
    from .shared_task_start import approved_card

    if deployment is None:
        try:
            deployment, _ = service._load_deployment()
        except (DomainError, OSError, ValueError, TypeError):
            deployment = None
    heartbeats = _heartbeats(service)
    now_mono = time.monotonic()
    now_wall = time.time()
    reclaimed = 0
    attempts = service.store.rows("attempts", role=role) if role else service.store.rows("attempts")
    for attempt in attempts:
        if not _is_headless(attempt):
            continue
        phase = attempt["state"]
        if phase not in ("claimed", "needs_verification"):
            continue
        lease = _lease(attempt)
        if (lease.get("state") != "issued" or not lease.get("poolCardId")
                or lease.get("salvageVerifierLeaseId")):
            continue
        lease_runner = lease.get("runnerInstanceId")
        if not isinstance(lease_runner, str) or not RUNNER_INSTANCE_ID_RE.fullmatch(lease_runner):
            continue
        if phase == "needs_verification":
            branch = service.branch(attempt["task_id"], attempt["role"])
            if branch.get("blocker") != "headless_coordinator_interrupted":
                continue
        run_id = str(lease.get("run") or "")
        if not HEX.fullmatch(run_id):
            continue
        last_hb = heartbeats.get(run_id)
        if last_hb is not None:
            hb_age = max(0.0, now_mono - last_hb)
        else:
            issued_at = lease.get("issuedAt")
            hb_age = (
                max(0.0, now_wall - float(issued_at))
                if isinstance(issued_at, (int, float)) and not isinstance(issued_at, bool)
                else RUNNER_HEARTBEAT_STALE_SECONDS
            )
        different_runner = bool(runner_instance_id and lease_runner != runner_instance_id)
        orphaned = (
            (phase == "needs_verification" and different_runner)
            or (phase == "claimed" and different_runner and hb_age >= RUNNER_INSTANCE_GRACE_SECONDS)
            or (phase in ("claimed", "needs_verification") and hb_age >= RUNNER_HEARTBEAT_STALE_SECONDS)
        )
        if not orphaned:
            continue
        from .readonly_mounts import MountError

        try:
            wt_meta = json.loads(attempt.get("worktree_json") or "{}")
        except (ValueError, TypeError):
            wt_meta = {}
        has_mounts = bool(isinstance(wt_meta, dict) and wt_meta.get("readonly_mounts"))
        reclaim_reason = "headless_runner_interrupted"
        mounts_detached = {}
        acl = None
        try:
            root, acl, frozen = service._manual_worktree_acl(attempt)
            acl.seal(root, require_no_write_handles=True, expected_root=frozen)
            if has_mounts and not acl.expect_mounted:
                mounts_detached = {"readonlyMountsDetached": True}
            acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
        except MountError as exc:
            if str(exc) != "readonly_mount_tampered" or acl is None or acl.expect_mounted:
                continue
            try:
                acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
            except (DomainError, OSError, ValueError):
                continue
            reclaim_reason = "readonly_mount_tampered"
            if has_mounts:
                mounts_detached = {"readonlyMountsDetached": True}
        except (DomainError, OSError, ValueError):
            # Fail closed: an open handle remains or worktree identity could not be verified.
            continue
        failed_lease = {
            **lease,
            **mounts_detached,
            "state": "failed",
            "diagnostic": {"reasonCode": reclaim_reason},
            "interruptedRecovery": True,
        }
        held = _record(service, attempt, failed_lease, "headless.runner_interrupted")
        service._hold_manual_worktree(
            held,
            reason_code=reclaim_reason,
            mounts_already_detached=bool(mounts_detached),
        )
        heartbeats.pop(run_id, None)
        clear_live_progress(service, run_id)
        _emit_event(
            service,
            task_id=attempt["task_id"],
            role=attempt["role"],
            kind="worker_blocked",
            text=f"{attempt['role']} headless runner interrupted; worktree sealed ({reclaim_reason})",
            meta={"reasonCode": reclaim_reason, "poolCardId": lease.get("poolCardId")},
        )
        if deployment:
            try:
                with service.store.connect() as conn:
                    link = pool_runtime.linked_run(conn, attempt["task_id"])
                    parent_card = approved_card(conn, link[0]) if link else None
                if link and parent_card and "cards" in parent_card.get("draft", {}):
                    pool_runtime._settle_run(
                        service, deployment, link[0], parent_card["draft"],
                        attempt["task_id"], attempt["role"], run_id,
                    )
            except (DomainError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                pass
        reclaimed += 1
    return reclaimed


def expire(service, deployment=None):
    from .task_stop_closeout import failed_before_claim, runner_interrupted_sealed

    reclaim_orphaned_leases(service)
    now = time.time()
    for attempt in service.store.rows("attempts"):
        if not _is_headless(attempt):
            continue
        lease = _lease(attempt)
        if (deployment is not None and lease.get("state") == "issued" and lease.get("salvageVerifierLeaseId")
                and attempt["state"] in ("claimed", "needs_verification")):
            try:
                advance_salvage(service, deployment, attempt, lease)
            except (DomainError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                pass
            continue
        if attempt["state"] not in ("manual_awaiting_claim", "claimed"):
            continue
        if lease.get("state") in ("failed", "finished") and (
                _result_valid(lease.get("result"))
                or failed_before_claim(service, attempt, lease)
                or runner_interrupted_sealed(lease)):
            _hold_finalized_lease(service, attempt, lease)
            clear_live_progress(service, lease.get("run"))
        elif lease and lease.get("deadline", 0) <= now:
            service._hold_manual_worktree(attempt, reason_code="headless_result_overdue")
            clear_live_progress(service, lease.get("run"))


_UNSET = object()


def _export_attempt_verify_material(attempt, *, card_verify_commands=None, verify_python_path=None) -> dict[str, Any] | None:
    from .verify_hooks import export_frozen_declarative_material, merge_verify_material

    try:
        wt_meta = json.loads(attempt.get("worktree_json") or "{}")
    except (ValueError, TypeError):
        wt_meta = {}
    base = str(wt_meta.get("base") or "") if isinstance(wt_meta, dict) else ""
    staging_repo = str(wt_meta.get("staging_repo") or "") if isinstance(wt_meta, dict) else ""
    repo_material = (
        export_frozen_declarative_material(Path(staging_repo), base)
        if (staging_repo and base and re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", base) and set(base) != {"0"})
        else None
    )
    return merge_verify_material(repo_material, card_verify_commands, verify_python_path)


def _payload(service, attempt, lease, *, verify_material=_UNSET):
    from .quota_telemetry import read_protected_quota
    from .verify_hooks import VerifyHookError

    task_id, role = attempt["task_id"], attempt["role"]
    task, branch = service.task(task_id), service.branch(task_id, role)
    write_paths = next((entry["exclusive_paths"] for entry in service.plan(task_id)
                        if entry["participant"] == role and entry.get("exclusive_paths")), [])
    try:
        wt_meta = json.loads(attempt.get("worktree_json") or "{}")
    except (ValueError, TypeError):
        wt_meta = {}
    base = str(wt_meta.get("base") or "") if isinstance(wt_meta, dict) else ""
    if verify_material is _UNSET:
        try:
            verify_material = _export_attempt_verify_material(
                attempt, card_verify_commands=lease.get("poolVerifyCommands"),
                verify_python_path=lease.get("poolVerifyPythonPath"),
            )
        except VerifyHookError as exc:
            diagnostic = {"reasonCode": exc.code}
            live = service.attempt(task_id, role, 1) or attempt
            live = _record(service, live, {**lease, "state": "failed", "diagnostic": diagnostic},
                           "headless.verify_config_invalid")
            service._hold_manual_worktree(live, reason_code=exc.code)
            _emit_event(service, task_id=task_id, role=role, kind="worker_blocked",
                        text=f"{role} verify config invalid ({exc.code})", meta=diagnostic)
            raise DomainError(exc.code, "项目冻结基线验证声明无效", exit_code=EXIT_BLOCKED) from None
    initial_ctx = 0.0
    ctx_source = "transcript_estimate"
    dep_cfg = None
    try:
        dep_cfg, _ = service._load_deployment()
        if isinstance(dep_cfg, dict):
            q = read_protected_quota(dep_cfg)
            role_q = q.get(role) if isinstance(q, dict) else None
            if isinstance(role_q, dict) and type(role_q.get("contextRatio")) in (int, float):
                initial_ctx = round(max(0.0, min(1.0, float(role_q["contextRatio"]))), 4)
                ctx_source = "quota_telemetry"
    except Exception:
        pass
    payload = {"ok": True, "run": {"id": lease["run"], "taskId": task_id,
                                    "workspace": attempt["target_workspace"],
                                    "workspaceIdentity": [attempt["target_workspace_dev"], attempt["target_workspace_ino"]],
                                    "title": task["title"],
                                    "scope": task["scope"], "taskRole": branch["task_role"],
                                    "writePaths": list(write_paths),
                                    **({"deadline": float(lease["deadline"])} if type(lease.get("deadline")) in (int, float) else {}),
                                    "maxReworkTurns": 3,
                                    "initialContextRatio": initial_ctx,
                                    "contextRatioSource": ctx_source,
                                    "verifyMaterial": verify_material,
                                    **({"base": base} if base else {})}}
    if wt_meta.get("readonly_mounts"):
        from .readonly_mounts import mirror_paths

        mount_pool = Path(dep_cfg["attempt_worktree"]["staging_repo"]).parent / "readonly_mounts"
        payload["run"]["readonlyMounts"] = mirror_paths(mount_pool, wt_meta["project_id"], wt_meta["readonly_mounts"])
    if isinstance(task, dict) and isinstance(branch, dict):
        payload["run"]["handoff"] = build_zero_context_handoff(task, branch, attempt, write_paths)
    for field in ("requestedModel", "requestedEffort", "approvedModelOverride", "zcodeSelectionDigest", "cliIdentity"):
        if field in lease:
            payload["run"][field] = lease[field]
    if "cliPinDigest" in lease:
        payload["run"]["cliPinDigest"] = lease["cliPinDigest"]
    if "poolCardId" in lease:
        payload["run"].update(poolCardId=lease["poolCardId"], poolTakeRequest=lease["poolTakeRequest"],
                              maxReworkTurns=3 if verify_material is not None else 1,
                              timeoutSeconds=lease.get("poolTimeoutSeconds", RUN_TIMEOUT))
        if verify_material is not None:
            from .verifier_runner import validate_native_verify_material, verifier_sid_from_deployment

            if verifier_sid_from_deployment(dep_cfg):
                try:
                    validate_native_verify_material(verify_material)
                except VerifyHookError:
                    pass
                else:
                    payload["run"]["allowTimeoutSalvage"] = True
        if lease.get("poolFeedback"):
            payload["run"]["reworkFeedback"] = lease["poolFeedback"]
    return payload


class _HeadlessNativeRuntime:
    """Adapter exposing a registered non-hook native endpoint (e.g. dsh) to headless broker ops."""

    def __init__(self, service, endpoint_id: str) -> None:
        self.service = service
        self.endpoint_id = endpoint_id

    def credentials(self) -> dict[str, str]:
        binding = self.service.binding(self.endpoint_id) or {}
        generation = str(binding.get("generation") or "0")
        secret = str(getattr(self.service, "_headless_internal_secret", "") or "")
        if not secret:
            secret = secrets.token_hex(32)
            self.service._headless_internal_secret = secret
        conn_id = f"headless-{self.endpoint_id}-g{generation}"
        conn_proof = hmac.new(secret.encode("ascii"), f"{self.endpoint_id}:{generation}".encode("ascii"),
                              hashlib.sha256).hexdigest()
        return {"connection_id": conn_id, "connection_proof": conn_proof}

    def _register_initial_connection(self, server) -> None:
        from contextlib import closing
        from .approval import register_connection

        creds = self.credentials()
        connection_id = creds["connection_id"]
        exists = None
        if server.proof_db.exists():
            with closing(sqlite3.connect(server.proof_db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                table = db.execute("SELECT 1 FROM sqlite_master WHERE name='trusted_connections'").fetchone()
                exists = table and db.execute(
                    "SELECT 1 FROM trusted_connections WHERE connection_id=?", (connection_id,),
                ).fetchone()
        if not exists:
            register_connection(
                server,
                connection_id=connection_id,
                credential_sha=hashlib.sha256(creds["connection_proof"].encode("ascii")).hexdigest(),
            )

    def server(self, caller, *, setup: bool = False):
        return self.service._load_coordinator_mcp_tool(
            "list_mcp_tasks",
            {"endpoint_id": self.endpoint_id, "tool_args": {}},
            caller,
            approval_setup=setup,
            kimiwork_internal=False,
            **({"codex_worker_internal": True} if self.endpoint_id == "codex" else {}),
            **({"zcode_worker_internal": True} if self.endpoint_id == "zcode" else {}),
        )[0]


def _headless_runtime_for(service, role: str):
    manual = service._manual_runtime_for(role)
    if manual is not None:
        return manual
    if role in (OPTIONAL_ROLES + EXTRA_OPTIONAL_CLI_ROLES) and role in getattr(service, "_headless_runner_roles", ()):
        cache = getattr(service, "_headless_native_runtimes", None)
        if not isinstance(cache, dict):
            cache = {}
            service._headless_native_runtimes = cache
        runtime = cache.get(role)
        if runtime is None:
            runtime = _HeadlessNativeRuntime(service, role)
            cache[role] = runtime
        return runtime
    return None


def _take(service, deployment, role, runtime, caller, run_id, *, cli_identity=None, runner_instance_id=None):
    binding = service.binding(role) or {}
    if role == "codex" and service._controller_binding_problem("codex")[0]:
        return {"ok": False, "code": "controller_binding_required"}
    if not _binding_fresh(binding):
        # The protected registration is available before the manual host binding
        # is verified. Do not open its business server until verification commits.
        endpoint = (runtime.headless_verification_endpoint(caller) if role in ROLES
                    else runtime.server(caller, setup=True).endpoint)
        service._verify_shared_live_binding(role, endpoint, method="protected-desktop-cli-broker")
    server = runtime.server(caller, setup=True)
    service._headless_runner_live[role] = time.monotonic()
    server._protected_headless = True
    request_id = run_id
    production = getattr(service, "_production_mode", False) is True
    if production:
        reclaim_orphaned_leases(
            service, deployment, role=None,
            runner_instance_id=runner_instance_id, desktop_session=caller.session_id,
        )
    attempts = service.store.rows("attempts", role=role)
    for attempt in attempts:
        lease = _lease(attempt)
        if request_id not in (lease.get("run"), lease.get("poolTakeRequest")):
            continue
        if lease.get("salvageVerifierLeaseId"):
            return {"ok": False, "code": "headless_run_stale"}
        if (_is_headless(attempt) and attempt["state"] == "claimed" and lease.get("state") == "issued"
                and lease.get("desktopSession") == caller.session_id and lease["deadline"] > time.time()
                and _active(service, deployment, attempt)):
            if lease.get("cliIdentity") == cli_identity and lease.get("poolTakeRequest", request_id) == request_id:
                _touch_heartbeat(service, lease["run"])
                return _payload(service, attempt, lease)
            return {"ok": False, "code": "headless_cli_identity_changed"}
        return {"ok": False, "code": "headless_run_stale"}

    from .dispatch_pool import occupied_attempt_roles
    from .pool_runtime import active_role_runs, linked_run, prepare_take
    from .shared_task_start import approved_card

    def awaiting_claim(attempt):
        if (attempt["state"] != "manual_awaiting_claim" or attempt["attempt_no"] != "1"
                or not _is_headless(attempt) or _lease(attempt)):
            return False
        try:
            return _active(service, deployment, attempt)
        except DomainError:
            return False

    if production:
        with service.store.connect() as conn:
            if role in occupied_attempt_roles(conn):
                return {"ok": True, "run": None, "waitSeconds": IDLE_WAIT_SECONDS}
            reserved = active_role_runs(conn, role)
        if reserved or not any(awaiting_claim(attempt) for attempt in attempts):
            run_id = prepare_take(service, deployment, role, request_id, cli_identity)
            if run_id == request_id:
                return {"ok": True, "run": None, "waitSeconds": IDLE_WAIT_SECONDS}
            attempts = service.store.rows("attempts", role=role)
    for attempt in attempts:
        if not awaiting_claim(attempt):
            continue
        task_id = attempt["task_id"]
        lease = {"source": "headless_cli_job", "state": "issued", "run": run_id,
                 "desktopSession": caller.session_id, "deadline": time.time() + RUN_TIMEOUT + 60}
        if runner_instance_id:
            lease["runnerInstanceId"] = runner_instance_id
            lease["issuedAt"] = time.time()
        if production:
            with service.store.connect() as conn:
                card = approved_card(conn, task_id)
                pool_run = linked_run(conn, task_id)
                if (pool_run and (pool_run[2] != role or pool_run[3] != run_id)
                        or not pool_run and run_id != request_id):
                    continue
                pool_feedback = None
                pool_verify_commands = None
                pool_verify_python_path = None
                pool_timeout = RUN_TIMEOUT
                warm_from = None
                if pool_run:
                    old = conn.execute(
                        "SELECT r.reason,a.native_delivery_json FROM dispatch_pool_runs r "
                        "LEFT JOIN attempts a ON a.task_id=r.execution_task_id AND a.role=r.role AND a.attempt_no='1' "
                        "WHERE r.task_id=? AND r.card_id=? AND r.reason IS NOT NULL "
                        "AND r.reason NOT IN ('headless_runner_interrupted','headless_coordinator_interrupted') "
                        "AND r.rescue=0 ORDER BY r.attempt DESC LIMIT 1",
                        (pool_run[0], pool_run[1]),
                    ).fetchone()
                    if old and public_reason(old[0]):
                        from .verify_hooks import stored_verify_failure

                        pool_feedback = old[0]
                        try:
                            prior_lease = json.loads(old[1] or "{}")
                        except ValueError:
                            prior_lease = {}
                        if isinstance(prior_lease, dict):
                            failure = stored_verify_failure(prior_lease, pool_feedback)
                            if failure:
                                name, code = failure["checkName"], failure["exitCode"]
                                preview = failure["outputPreview"]
                                pool_feedback += f" [{name} exit={code}]: {preview}"
                    parent_card = approved_card(conn, pool_run[0])
                    if isinstance(parent_card, dict):
                        p_cards = (parent_card.get("draft") or {}).get("cards") or []
                        for c_def in p_cards:
                            if isinstance(c_def, dict) and c_def.get("cardId") == pool_run[1]:
                                pool_verify_commands = c_def.get("verifyCommands")
                                pool_verify_python_path = c_def.get("verifyPythonPath")
                                pool_timeout = c_def.get("timeoutSeconds", RUN_TIMEOUT)
                                from .pool_runtime import preload_warm_handoff

                                try:
                                    warm_from = preload_warm_handoff(service, conn, attempt, pool_run, c_def)
                                except (DomainError, OSError, ValueError) as exc:
                                    code = ("readonly_mount_tampered" if str(exc) == "readonly_mount_tampered"
                                            else "headless_diff_unverified")
                                    diagnostic = {"reasonCode": code}
                                    failed = _record(service, attempt, {**lease, "state": "failed",
                                                     "diagnostic": diagnostic}, "headless.warm_handoff_blocked")
                                    service._hold_manual_worktree(failed, reason_code=code)
                                    return {"ok": True, "state": "blocked", "code": code}
                                break
            if pool_run:
                lease["poolTakeRequest"] = request_id
                lease["poolCardId"] = pool_run[1]
                lease["poolTimeoutSeconds"] = pool_timeout
                lease["deadline"] = time.time() + pool_timeout + 180
                if warm_from is not None:
                    warm_number, warm_failure, warm_commit = warm_from
                    lease["warmInputCommit"] = warm_commit
                    warm_message = f"工作区已预载第 {warm_number} 轮合规改动，HEAD 仍为原基线。请查看 git diff 及新文件后增量修复。"
                    if warm_failure:
                        title, exit_code = warm_failure["checkName"], warm_failure["exitCode"]
                        preview = warm_failure["outputPreview"]
                        warm_message += f"\nverify_hook_failed [{title} exit={exit_code}]: {preview}"
                        if pool_feedback and preview in pool_feedback:
                            pool_feedback = None
                    pool_feedback = f"{warm_message}\n{pool_feedback or ''}".strip()
                if pool_feedback:
                    lease["poolFeedback"] = pool_feedback
                if pool_verify_commands:
                    lease["poolVerifyCommands"] = pool_verify_commands
                if pool_verify_python_path:
                    lease["poolVerifyPythonPath"] = pool_verify_python_path
        try:
            verify_material = _export_attempt_verify_material(
                attempt, card_verify_commands=lease.get("poolVerifyCommands"),
                verify_python_path=lease.get("poolVerifyPythonPath"),
            )
        except Exception as exc:
            from .verify_hooks import VerifyHookError
            if isinstance(exc, VerifyHookError):
                diagnostic = {"reasonCode": exc.code}
                live = _record(service, attempt, {**lease, "state": "failed", "diagnostic": diagnostic},
                               "headless.verify_config_invalid")
                service._hold_manual_worktree(live, reason_code=exc.code)
                _emit_event(service, task_id=task_id, role=role, kind="worker_blocked",
                            text=f"{role} verify config invalid ({exc.code})", meta=diagnostic)
                raise DomainError(exc.code, "项目冻结基线验证声明无效", exit_code=EXIT_BLOCKED) from None
            raise
        if not production:
            with service.store.connect() as conn:
                card = approved_card(conn, task_id)
        frozen = (card or {}).get("cliExecutionIdentities", {}).get(role)
        if ((not frozen and getattr(service, "_headless_require_cli_identity", False))
                or (frozen and cli_identity != frozen)
                or (not frozen and cli_identity and cli_identity["trustMode"] != "pinned_sha256")):
            return {"ok": False, "code": "headless_cli_identity_changed"}
        if cli_identity:
            lease["cliIdentity"] = cli_identity
        overrides = card["draft"].get("modelOverrides", {}) if card else {}
        if role in overrides:
            lease["requestedModel"] = overrides[role]
            effort = card["draft"].get("effortOverrides", {}).get(role)
            if effort is not None:
                lease["requestedEffort"] = effort
            if role == "antigravity":
                # The durable start card validated this selection against the
                # registered catalog. Bind the same selection to its CLI pin.
                if not frozen:
                    return {"ok": False, "code": "headless_cli_identity_unverified"}
                lease["approvedModelOverride"] = {
                    "model": overrides[role],
                    "effort": effort,
                    "cliIdentityDigest": frozen["cliIdentityDigest"],
                }
        if role == "zcode":
            lease["cliPinDigest"] = card["zcodePinDigest"]
            if "requestedEffort" in lease:
                lease["zcodeSelectionDigest"] = card.get("zcodeSelectionDigest")
        attempt = _record(service, attempt, lease, "headless.job_reserved")
        try:
            claim = _run_tool(service, runtime, server, attempt, lease, "trisession_claim_task", {"taskId": task_id})
            if claim.get("state") != "claimed" or claim.get("workspace") != attempt["target_workspace"]:
                raise ValueError("headless worktree was not activated")
        except (DomainError, EndpointError, IntentError, OSError, ValueError, sqlite3.Error):
            live = service.attempt(task_id, role, 1)
            diagnostic = {"reasonCode": "headless_claim_unverified"}
            live = _record(service, live, {**lease, "state": "failed", "diagnostic": diagnostic},
                           "headless.claim_failed")
            service._hold_manual_worktree(live, reason_code=diagnostic["reasonCode"])
            _emit_event(service, task_id=task_id, role=role, kind="worker_blocked",
                        text=f"{role} headless claim unverified", meta=diagnostic)
            raise
        _emit_event(service, task_id=task_id, role=role, kind="worker_claimed",
                    text=f"{role} headless job claimed", meta={"runId": run_id})
        return _payload(service, attempt, lease, verify_material=verify_material)
    return {"ok": True, "run": None, "waitSeconds": IDLE_WAIT_SECONDS}


def _compute_sealed_diff_stats(git_fn, repo: Path, root: Path, base: str, directory: Path,
                               changed: list[str], untracked: list[bytes]) -> dict[str, int]:
    """Compute bounded objective file/line diff stats from the already-sealed worktree."""
    insertions = 0
    deletions = 0
    seen_tracked: set[str] = set()
    deadline = time.monotonic() + 5.0
    max_untracked_files = 256
    max_total_bytes = 8 * 1024 * 1024
    total_read = 0
    try:
        raw_numstat = git_fn(
            repo, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--numstat", "-z",
            base, "--", ".", worktree=root, metadata=directory,
            output_limit=256 * 1024, deadline=deadline,
        )
        for rec in raw_numstat.split(b"\0"):
            if not rec:
                continue
            parts = rec.split(b"\t", 2)
            if len(parts) < 3:
                continue
            rel = parts[2].decode("utf-8", errors="replace")
            seen_tracked.add(rel)
            if parts[0].isdigit() and parts[1].isdigit():
                insertions += int(parts[0])
                deletions += int(parts[1])
        scanned = 0
        for raw_rel in untracked:
            if scanned >= max_untracked_files or total_read >= max_total_bytes or time.monotonic() >= deadline:
                break
            if not raw_rel:
                continue
            rel = raw_rel.decode("utf-8", errors="replace")
            if rel in seen_tracked:
                continue
            path = root / rel
            try:
                st = path.lstat()
                if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size <= 0 or st.st_size > 1_048_576:
                    continue
                if total_read + st.st_size > max_total_bytes:
                    continue
                scanned += 1
                data = path.read_bytes()
                total_read += len(data)
                if b"\x00" in data:
                    continue
                insertions += data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
            except OSError:
                continue
    except Exception:
        return {"files": len(changed), "insertions": 0, "deletions": 0}
    return {"files": len(changed), "insertions": insertions, "deletions": deletions}


def _salvage_enqueue(service, caller, attempt, lease, result, root, acl, frozen, sealed_sha):
    from .verify_hooks import VerifyHookError
    from .verifier_runner import (
        LEASE_SECONDS, SALVAGE_CLOSEOUT_GRACE, STOP_GRACE, enqueue_pending_lease, validate_distinct_verifier_sid,
        validate_native_verify_material,
    )
    from .verifier_sandbox import lease_package_sid

    config, _ = service._load_deployment()
    sid = validate_distinct_verifier_sid(config or {})
    if not sid:
        raise VerifyHookError("headless_timed_out")
    material = _export_attempt_verify_material(
        attempt, card_verify_commands=lease.get("poolVerifyCommands"),
        verify_python_path=lease.get("poolVerifyPythonPath"),
    )
    if isinstance(getattr(acl, "readonly_mounts", None), dict) and acl.readonly_mounts:
        material = {**material, "readonlyMounts": acl.readonly_mounts}
    validate_native_verify_material(material)
    _require_lease_active(lease)

    def grant(run_id):
        acl.grant_read_only(root, sid, expected_root=frozen, package_sid=lease_package_sid(run_id))

    def bind(conn, verifier_lease_id):
        now = utcnow()
        linked = {**lease, "result": result, "salvageVerifierLeaseId": verifier_lease_id,
                  "workerDeadline": lease["deadline"],
                  "deadline": time.time() + LEASE_SECONDS + STOP_GRACE + SALVAGE_CLOSEOUT_GRACE}
        changed = conn.execute(
            "UPDATE attempts SET native_delivery_json=?,updated_at=? WHERE task_id=? AND role=? "
            "AND attempt_no=? AND state='claimed' AND native_delivery_json=?",
            (canonical(linked), now, attempt["task_id"], attempt["role"], attempt["attempt_no"],
             attempt["native_delivery_json"]),
        )
        if changed.rowcount != 1:
            raise PermissionError("verify_lease_changed")
        conn.execute(
            "INSERT INTO events(ts,type,task_id,role,actor,payload) VALUES(?,?,?,?,?,?)",
            (now, "headless.salvage_verification_queued", attempt["task_id"], attempt["role"], attempt["role"],
             canonical({"leaseId": verifier_lease_id})),
        )

    enqueue_pending_lease(
        service, task_id=attempt["task_id"], role=attempt["role"], attempt_no=attempt["attempt_no"],
        worktree_root=str(root), worktree_sha256=sealed_sha, material=material,
        expected_root=frozen, prepare_acl=grant, bind_intent=bind,
    )
    service._headless_salvage_callers[lease["run"]] = caller
    _touch_heartbeat(service, lease["run"])


def _finish_salvage_failure(service, attempt, lease, result, reason, *, verify_failure=None):
    diagnostic = {"reasonCode": reason, **({"verifyFailure": verify_failure} if verify_failure else {})}
    attempt = _record(service, attempt, {**lease, "state": "failed", "result": result, "diagnostic": diagnostic},
                      "headless.salvage_verification_failed")
    service._hold_manual_worktree(attempt, reason_code=reason)
    getattr(service, "_headless_salvage_callers", {}).pop(lease["run"], None)
    clear_live_progress(service, lease["run"])
    return {"ok": True, "state": "blocked", "code": reason}


def advance_salvage(service, deployment, attempt, lease, *, caller=None):
    """Resume only a sealed job with a completed, bound independent verifier receipt."""
    from .pool_runtime import linked_run
    from .verifier_runner import get_finished_lease, verifier_sid_from_deployment
    from .verifier_sandbox import lease_package_sid
    from .verify_hooks import valid_verify_failure

    result = lease["result"]
    scope = (attempt["task_id"], attempt["role"], attempt["attempt_no"])
    lease_id = lease["salvageVerifierLeaseId"]
    with service.store.connect() as conn:
        state = conn.execute(
            "SELECT state,result_json,run_id FROM native_verify_leases WHERE lease_id=? AND task_id=? AND role=? AND attempt_no=?",
            (lease_id, *scope),
        ).fetchone()
        if state and state[0] == "claimed":
            # Only the verifier may move a claimed lease past its drain handshake.
            return {"ok": True, "state": "verifying"}
        linked = linked_run(conn, attempt["task_id"])
        finished = get_finished_lease(
            conn, task_id=scope[0], role=scope[1], attempt_no=scope[2],
            worktree_sha256=result["verifyWorktreeSha256"], config_sha256=result["verifyConfigSha256"],
        ) if state and state[0] == "finished" else None
    parent = service.store.row("tasks", task_id=linked[0]) if linked else None
    leaf = service.store.row("tasks", task_id=attempt["task_id"]) or {}
    retry = leaf.get("cancel_reason") == "pool_card_retry_requested"
    overdue = _lease_remaining_sec(lease) <= 0
    if (not retry and not overdue and attempt["state"] == "claimed"
            and parent and parent.get("status") == "paused" and parent.get("cancel_state") != "requested"
            and leaf.get("cancel_state") != "requested"):
        return {"ok": True, "state": "verifying"}
    try:
        active = attempt["state"] == "claimed" and not overdue and _active(service, deployment, attempt)
    except DomainError:
        active = False

    verdict = json.loads(state[1]) if state else {}
    checks_failed = bool(state and (
        state[0] == "rejected" and verdict.get("reasonCode") != "verify_lease_expired"
        or state[0] == "finished" and verdict.get("passed") is not True
    ))
    if active and state:
        if state[0] in ("preparing", "pending"):
            _touch_heartbeat(service, lease["run"])
            return {"ok": True, "state": "verifying"}
        if finished and finished["lease_id"] == lease_id:
            count = len(json.loads(finished["material_json"])["checks"])
            checks_failed = verdict.get("verifyPassedCount") != count
            if not checks_failed:
                callers = getattr(service, "_headless_salvage_callers", {})
                caller = caller if caller is not None else callers.get(lease["run"])
                try:
                    require_medium_dsh(caller, service._medium_dsh_sid, service._current_desktop_session(),
                                       no_ui_access=True)
                except (DomainError, PermissionError):
                    return {"ok": True, "state": "verifying"}
                runtime = _headless_runtime_for(service, attempt["role"])
                if runtime is None:
                    return {"ok": True, "state": "verifying"}
                try:
                    return _finish(service, runtime, caller, attempt, lease, result)
                except DomainError as exc:
                    latest = service.attempt(scope[0], scope[1], int(scope[2]))
                    if latest and _lease(latest).get("state") == "issued":
                        reason = exc.code if public_reason(exc.code) else "headless_handback_unverified"
                        return _finish_salvage_failure(service, latest, lease, result, reason)
                    return {"ok": True, "state": "blocked", "code": exc.code}
                finally:
                    latest = service.attempt(scope[0], scope[1], int(scope[2]))
                    if not latest or _lease(latest).get("state") != "issued":
                        callers.pop(lease["run"], None)
                        clear_live_progress(service, lease["run"])

    if state and state[0] in ("preparing", "pending"):
        try:
            sid = verifier_sid_from_deployment(deployment)
            if not sid:
                return {"ok": True, "state": "verifying"}
            root, acl, frozen = service._manual_worktree_acl(attempt)
            acl.revoke_sid(root, sid, expected_root=frozen,
                           **({"package_sid": lease_package_sid(state[2])} if isinstance(getattr(acl, "readonly_mounts", None), dict)
                               and acl.readonly_mounts else {}))
            acl.verify(root, writable=False, expected_root=frozen, require_no_write_handles=True)
        except (DomainError, OSError, ValueError, TypeError):
            return {"ok": True, "state": "verifying"}
        with service.store.connect() as conn:
            changed = conn.execute(
                "UPDATE native_verify_leases SET state='rejected', result_json='{}', updated_at=? "
                "WHERE lease_id=? AND state IN ('preparing','pending')",
                (utcnow(), lease_id),
            ).rowcount
        if changed != 1:
            return {"ok": True, "state": "verifying"}

    if retry:
        reason = "pool_card_retry_requested"
    elif checks_failed:
        reason = "verify_hook_failed"
    elif lease.get("salvageCoordinatorInterrupted"):
        reason = "headless_coordinator_interrupted"
    elif overdue or not state or verdict.get("reasonCode") == "verify_lease_expired":
        reason = "headless_timed_out"
    else:
        reason = "headless_interrupted_hold"
    failure = verdict.get("verifyFailure") if reason == "verify_hook_failed" else None
    return _finish_salvage_failure(service, attempt, lease, result, reason,
                                   verify_failure=failure if valid_verify_failure(failure) else None)


def _finish(service, runtime, caller, attempt, lease, result):
    from .attempt_worktree import _git, _headless_untracked_files, _verify_tree_paths, _worktree_metadata
    from .verify_hooks import (
        VerifyHookError,
        compute_worktree_content_sha256,
        declarative_config_info,
        merge_verify_material_info,
    )

    task_id, role = attempt["task_id"], attempt["role"]
    if result["outcome"] != "completed":
        diagnostic = _result_diagnostic(result)
        _remember_dsh_sandbox_failure(service, role, lease, result, diagnostic["reasonCode"])
        attempt = _record(service, attempt, {**lease, "state": "failed", "result": result, "diagnostic": diagnostic},
                          "headless.job_failed")
        service._hold_manual_worktree(attempt, reason_code=diagnostic["reasonCode"])
        _emit_event(service, task_id=task_id, role=role, kind="worker_blocked",
                    text=f"{role} headless job failed: {diagnostic['reasonCode']}", meta=diagnostic)
        return {"ok": True, "state": "blocked", "code": diagnostic["reasonCode"]}
    stage = "headless_seal_unverified"
    mounts_detached = {}
    has_deadline = isinstance(lease, dict) and ("deadline" in lease or "desktopSession" in lease)
    seal_acl = None
    seal_has_mounts = False
    try:
        meta = service._worktree_validate(attempt, at_base=True)
        seal_has_mounts = bool(meta.get("readonly_mounts"))
        root, acl, frozen = service._manual_worktree_acl(attempt)
        seal_acl = acl
        acl.seal(root, require_no_write_handles=True, expected_root=frozen)
        if seal_has_mounts and not acl.expect_mounted:
            mounts_detached = {"readonlyMountsDetached": True}
        acl.verify(root, writable=False, expected_root=frozen)
        dl_mono, dl_epoch = _require_lease_active(lease) if has_deadline else (None, None)
        stage = "headless_diff_unverified"
        _verify_tree_paths(root)
        repo = Path(meta["staging_repo"])
        decl_info = None
        base_oid = str(meta.get("base") or "")
        if re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", base_oid) and set(base_oid) != {"0"}:
            try:
                decl_info = declarative_config_info(repo, meta["base"], deadline_mono=dl_mono)
            except VerifyHookError as exc:
                if has_deadline and exc.code == "verify_hook_timeout" and _lease_remaining_sec(lease) <= 0.0:
                    stage = "headless_result_overdue"
                    raise DomainError("headless_result_overdue", "项目冻结基线核验期间租约已过期", exit_code=EXIT_BLOCKED) from None
                stage = exc.code
                raise DomainError(exc.code, "项目冻结基线验证声明无效", exit_code=EXIT_BLOCKED) from None
        if result.get("salvagedAfterTimeout") and not lease.get("poolVerifyCommands"):
            stage = "verify_hook_failed"
            raise DomainError(stage, "超时挽救缺少已批准的卡级验证命令", exit_code=EXIT_BLOCKED)
        decl_info = merge_verify_material_info(
            decl_info, lease.get("poolVerifyCommands"), lease.get("poolVerifyPythonPath"),
        )
        if decl_info is not None:
            decl_sha, min_required = decl_info
            if has_deadline:
                dl_mono, dl_epoch = _require_lease_active(lease)
            try:
                sealed_wt_sha = compute_worktree_content_sha256(
                    root, deadline_mono=dl_mono, deadline_epoch=dl_epoch
                )
            except VerifyHookError as exc:
                if has_deadline and exc.code == "verify_hook_timeout" and _lease_remaining_sec(lease) <= 0.0:
                    stage = "headless_result_overdue"
                    raise DomainError("headless_result_overdue", "封存验算期间租约已过期", exit_code=EXIT_BLOCKED) from None
                stage = exc.code if exc.code in ("verify_hook_failed", "verify_hook_config_invalid", "verify_hook_timeout") else "verify_hook_failed"
                raise DomainError(stage, "项目验证声明工作树散列校验失败", exit_code=EXIT_BLOCKED) from None
            if has_deadline:
                _require_lease_active(lease)
            req_ok = (
                result.get("verifyRunId") == lease.get("run")
                and result.get("verifyConfigSha256") == decl_sha
                and result.get("verifyWorktreeSha256") == sealed_wt_sha
                and result.get("verifyRequiredPassed") == min_required
                and type(result.get("verifyPassedCount")) is int
                and result["verifyPassedCount"] >= min_required
            )
            if not req_ok:
                stage = "verify_hook_failed"
                raise DomainError("verify_hook_failed", "项目验证声明证据缺失或与封存工作树不一致", exit_code=EXIT_BLOCKED)
        directory = _worktree_metadata(repo, root, meta["branch"], meta["base"], meta["base"])
        modified = _git(repo, "diff", "--no-renames", "--name-only", "-z", meta["base"], "--", ".", worktree=root, metadata=directory)
        new = _headless_untracked_files(repo, root, directory)
        changed = sorted({item.decode("utf-8") for item in (*modified.split(b"\0"), *new) if item})
        if role == "dsh" and result.get("sandboxFailureObserved") is True:
            stage = "headless_sandbox_failed"
            raise DomainError(stage, "DSH 本地沙箱 ACL 授权失败，未通过受控命令验证，拒绝标绿", exit_code=EXIT_BLOCKED)
        if not changed:
            if result.get("sandboxFailureObserved") is True:
                stage = "headless_sandbox_failed"
                raise DomainError(stage, "无头沙箱失败，且无已封存的工作树改动", exit_code=EXIT_BLOCKED)
            if result.get("toolPermissionDeniedObserved") is True:
                stage = "headless_tool_permission_denied"
                raise DomainError(stage, "无头执行报告工具权限被拒绝，且无已封存的工作树改动", exit_code=EXIT_BLOCKED)
            stage = "headless_no_project_changes"
            raise DomainError(
                stage,
                "无头执行未产生工作树差异（零改动只读交付已延后，须落盘受控工作树工件）",
                exit_code=EXIT_BLOCKED,
            )
        try:
            service._check_exclusive_paths(task_id, role, [{"path": str(root / item)} for item in changed], str(root))
        except DomainError as exc:
            if exc.code == "exclusive_path_violation":
                stage = "headless_write_scope_mismatch"
            raise
        stage = "headless_handback_unverified"
        if has_deadline:
            _require_lease_active(lease)
        independent_required = bool(result.get("salvagedAfterTimeout") or meta.get("readonly_mounts") and decl_info)
        if independent_required and not lease.get("salvageVerifierLeaseId"):
            try:
                _salvage_enqueue(service, caller, attempt, lease, result, root, acl, frozen, sealed_wt_sha)
            except (DomainError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                latest = service.attempt(attempt["task_id"], attempt["role"], int(attempt["attempt_no"]))
                if latest and _lease(latest).get("salvageVerifierLeaseId"):
                    return {"ok": True, "state": "verifying"}
                reason = "headless_timed_out" if result.get("salvagedAfterTimeout") else "verify_hook_failed"
                return _finish_salvage_failure(service, attempt, {**lease, **mounts_detached}, result, reason)
            return {"ok": True, "state": "verifying"}
        completion_kind = "code_changes"
        diff_stats = _compute_sealed_diff_stats(_git, repo, root, meta["base"], directory, changed, new)
        sealed = {**lease, **mounts_detached, "state": "finished", "result": result, "pathsSha256": digest(changed),
                  "completionKind": completion_kind, "changedPaths": changed[:20],
                  "changedCount": len(changed), "diffStats": diff_stats}
        evidence = canonical({
            "origin": "headless_cli_job", "taskId": task_id, "role": role,
            "base": meta["base"], "changedPaths": changed, "completionKind": completion_kind,
            "noProjectChangesWarning": False, "readback": result,
            **({"cliPinDigest": lease["cliPinDigest"]} if role == "zcode" else {}),
        }).encode("utf-8")
        receipt_sha = hashlib.sha256(evidence).hexdigest()
        sealed["receiptSha256"] = receipt_sha
        attempt = _record(service, attempt, sealed, "headless.job_completed")
        artifact = root / pin_material(attempt)[0]
        with artifact.open("xb") as stream:
            stream.write(evidence)
        item = {"path": str(artifact), "sha256": receipt_sha}
        claim = service._attempt_receipt(task_id, role, 1, "claim", "accepted")
        if not claim:
            raise ValueError("headless claim receipt is missing")
        server = runtime.server(caller, setup=True)
        server._protected_headless = True
        summary = "Headless CLI result with a managed job readback"
        stored = _run_tool(service, runtime, server, attempt, sealed, "trisession_submit_result",
                           {"taskId": task_id, "claimReceiptId": claim["receipt_id"],
                            "summary": summary,
                            "artifacts": [item], "evidence": [item],
                            "assertions": [{"name": "Managed CLI exit and scoped Git changes verified", "passed": True}]})
        handback_meta = {
            "completionKind": completion_kind,
            "changedCount": len(changed),
            "receiptId": stored.get("receiptId"),
            "declarativeVerified": bool(decl_info is not None),
        }
        for tk in ("reworkTurns", "sessionReusedCount", "sessionResetCount", "contextRatioMilli"):
            if tk in result:
                handback_meta[tk] = result[tk]
        _emit_event(service, task_id=task_id, role=role, kind="worker_handback",
                    text=summary, meta=handback_meta)
        return {"ok": True, "state": stored["state"], "receiptId": stored["receiptId"]}
    except (DomainError, EndpointError, IntentError, OSError, ValueError, sqlite3.Error, RecursionError) as exc:
        if seal_has_mounts and seal_acl is not None and not seal_acl.expect_mounted:
            mounts_detached = {"readonlyMountsDetached": True}
        if isinstance(exc, DomainError) and exc.code in {
                "verify_hook_failed", "verify_hook_config_invalid", "verify_hook_timeout", "headless_result_overdue",
                "readonly_mount_tampered"}:
            stage = exc.code
        elif str(exc) == "readonly_mount_tampered":
            stage = "readonly_mount_tampered"
        diagnostic = {"reasonCode": stage}
        _remember_dsh_sandbox_failure(service, role, lease, result, stage)
        if stage == "headless_no_project_changes":
            diagnostic.update({"completionKind": "empty_code_change_warning",
                               "warning": "code_not_written_to_worktree"})
        latest = service.attempt(task_id, role, 1)
        if latest and latest["state"] != "handed_back":
            # Retain a completed lease's pin identity for startup recovery.
            saved_lease = _lease(latest)
            if saved_lease.get("state") == "finished":
                service._reconcile_uncommitted_headless_worktree(latest)
            recovery_state = "finished" if saved_lease.get("state") == "finished" else "failed"
            latest = _record(service, latest, {**saved_lease, **mounts_detached, "state": recovery_state, "result": result,
                                               "diagnostic": diagnostic}, "headless.handback_failed")
            service._hold_manual_worktree(
                latest,
                reason_code=stage,
                mounts_already_detached=bool(mounts_detached),
            )
        _emit_event(service, task_id=task_id, role=role, kind="worker_blocked",
                    text=f"{role} headless handback blocked: {stage}", meta=diagnostic)
        raise


def handle(service, req, caller):
    op = req["op"]
    fields = {"op", "role", "runnerProof", "runId"}
    if op == "headless_finish":
        fields.add("result")
    if op in ("headless_take", "headless_status", "headless_finish") and "cliIdentity" in req:
        fields.add("cliIdentity")
    if op in ("headless_take", "headless_status", "headless_finish") and "runnerInstanceId" in req:
        fields.add("runnerInstanceId")
    if op == "headless_status" and "liveProgress" in req:
        fields.add("liveProgress")
    if op in ("headless_take", "headless_status") and "availableModels" in req:
        fields.add("availableModels")
        if "availableEfforts" in req:
            fields.add("availableEfforts")
        if req.get("role") == "zcode" and "zcodeSelectionDigest" in req:
            fields.add("zcodeSelectionDigest")
    role, proof = req.get("role"), req.get("runnerProof")
    runner_instance_id = req.get("runnerInstanceId")
    if (set(req) != fields or not isinstance(role, str) or role not in getattr(service, "_headless_runner_roles", ())
            or (role == "zcode" and not zcode_registered(service))
            or (runner_instance_id is not None and (
                not isinstance(runner_instance_id, str)
                or not RUNNER_INSTANCE_ID_RE.fullmatch(runner_instance_id)
            ))
            or not isinstance(proof, str) or not HEX.fullmatch(proof)
            or not hmac.compare_digest(hashlib.sha256(proof.encode()).hexdigest(),
                                       service._headless_runner_credential_sha)):
        return {"ok": False, "code": "headless_runner_denied"}
    try:
        with service.store.lock(), service.op_lock:
            deployment, _ = service._load_deployment()
            if not deployment or not enabled(service, deployment):
                return {"ok": False, "code": "headless_runner_denied"}
            require_medium_dsh(caller, service._medium_dsh_sid, service._current_desktop_session(), no_ui_access=True)
            runtime = _headless_runtime_for(service, role)
            if not runtime:
                return {"ok": False, "code": "headless_runner_denied"}
            run_id = req["runId"]
            if not isinstance(run_id, str) or not HEX.fullmatch(run_id):
                return {"ok": False, "code": "headless_run_stale"}
            if op == "headless_cli_pin":
                from .cli_repin import enrolled_pin, runtime_pin

                with service.store.connect() as conn:
                    current = runtime_pin(conn, role, enrolled_pin(service, role))
                return {"ok": True, "cliPin": current["pin"], "generation": current["generation"]}
            cli_identity = req.get("cliIdentity")
            observed_at = time.monotonic()
            if (op == "headless_take"
                    and set(req) <= {"op", "role", "runnerProof", "runId", "cliIdentity", "runnerInstanceId"}
                    and "cliIdentity" in req and cli_identity is None):
                getattr(service, "_headless_cli_identities", {}).pop(role, None)
                getattr(service, "_headless_model_catalogs", {}).pop(role, None)
                service._headless_runner_live.pop(role, None)
                return {"ok": True, "state": "unavailable", "waitSeconds": IDLE_WAIT_SECONDS}
            identity_advertised = "cliIdentity" in req
            if (((identity_advertised and (cli_identity is not None or op == "headless_take")) or (
                    op == "headless_take" and getattr(service, "_headless_require_cli_identity", False)
                )) and not cli_identity_is_valid(cli_identity)):
                return {"ok": False, "code": "headless_cli_identity_unverified"}
            if cli_identity and role in getattr(service, "_headless_installed_pins", {}):
                from .cli_repin import enrolled_pin, runtime_pin

                trust = cli_identity["trustMode"]
                if trust in ("pinned_sha256", "re_pinned_high_il"):
                    try:
                        with service.store.connect() as conn:
                            effective = runtime_pin(conn, role, enrolled_pin(service, role))
                        pin_matches = (bool(effective["generation"]) == (trust == "re_pinned_high_il")
                                       and cli_identity["cliSha256"] == effective["pin"]["sha256"])
                    except (OSError, ValueError, sqlite3.Error):
                        if op == "headless_take":
                            raise
                        pin_matches = False
                    if not pin_matches:
                        if op == "headless_take":
                            return {"ok": False, "code": "headless_cli_identity_changed"}
                        # This optional observation cannot invalidate the original receipt.
                        cli_identity = None
            catalog = None
            efforts = {}
            selection_digest = req.get("zcodeSelectionDigest")
            if "availableModels" in req:
                from .model_probe import (
                    REASONING_EFFORTS, ROLE_EFFORT_OVERRIDES, ROLE_MODEL_CATALOG_ROLES,
                    validate_effort_override, validate_model_override,
                )
                models = req["availableModels"]
                if (not isinstance(models, list) or len(models) > (1 if role == "zcode" else 128)
                        or (models and role not in ROLE_MODEL_CATALOG_ROLES)):
                    return {"ok": False, "code": "bad_model_override"}
                try:
                    catalog = frozenset(validate_model_override(model) for model in models)
                    raw_efforts = req.get("availableEfforts", {})
                    if (not isinstance(raw_efforts, dict) or not raw_efforts.keys() <= catalog
                            or (raw_efforts and role not in ROLE_EFFORT_OVERRIDES)):
                        raise ValueError("bad_effort_override")
                    for mid, values in raw_efforts.items():
                        if not isinstance(values, list) or len(values) > len(REASONING_EFFORTS):
                            raise ValueError("bad_effort_override")
                        efforts[mid] = frozenset(
                            validate_effort_override(value, supported_efforts=REASONING_EFFORTS) for value in values
                        )
                    if role == "zcode" and (catalog != efforts.keys()
                            or any(len(values) < 2 for values in efforts.values())
                            or (bool(catalog) != (isinstance(selection_digest, str)
                                                 and HEX.fullmatch(selection_digest) is not None))
                            or (not catalog and selection_digest is not None)):
                        raise ValueError("bad_effort_override")
                except ValueError:
                    return {"ok": False, "code": "bad_model_override"}
            if op == "headless_take":
                if cli_identity:
                    if not hasattr(service, "_headless_cli_identities"):
                        service._headless_cli_identities = {}
                    prior = service._headless_cli_identities.get(role)
                    if prior and prior[1] != cli_identity:
                        getattr(service, "_headless_model_catalogs", {}).pop(role, None)
                    service._headless_cli_identities[role] = time.monotonic(), dict(cli_identity)
                    response = _take(service, deployment, role, runtime, caller, run_id,
                                     cli_identity=cli_identity, runner_instance_id=runner_instance_id)
                else:
                    response = _take(service, deployment, role, runtime, caller, run_id,
                                     runner_instance_id=runner_instance_id)
                if response.get("ok") is True:
                    _remember_models(service, role, catalog, efforts, selection_digest)
                    if isinstance(response.get("run"), dict) and response["run"].get("id"):
                        _touch_heartbeat(service, response["run"]["id"])
                return response
            for attempt in service.store.rows("attempts", role=role):
                lease = _lease(attempt)
                if (not _is_headless(attempt) or lease.get("run") != run_id
                        or lease.get("desktopSession") != caller.session_id):
                    continue
                if attempt["state"] == "handed_back":
                    clear_live_progress(service, run_id)
                    require_completed(attempt)
                    if op == "headless_finish" and req["result"] != lease["result"]:
                        return {"ok": False, "code": "headless_result_changed"}
                    receipt = service._attempt_receipt(attempt["task_id"], role, 1, "handback", "accepted")
                    if receipt:
                        return {"ok": True, "state": "accepted", "receiptId": receipt["receipt_id"],
                                **(dsh_sandbox_status(service, role) if op == "headless_status" else {})}
                    break
                if lease.get("salvageVerifierLeaseId") and lease.get("state") == "issued":
                    if op != "headless_finish":
                        return {"ok": True, "active": False, **dsh_sandbox_status(service, role)}
                    if req["result"] != lease["result"]:
                        return {"ok": False, "code": "headless_result_changed"}
                    try:
                        return advance_salvage(service, deployment, attempt, lease, caller=caller)
                    finally:
                        _remember_runner_report(service, role, cli_identity, advertised=identity_advertised,
                                                observed_at=observed_at)
                if (attempt["state"] in ("claimed", "needs_verification", "stopped")
                        and lease["state"] in ("failed", "finished")):
                    clear_live_progress(service, run_id)
                    outcome = lease.get("result")
                    diagnostic = lease.get("diagnostic")
                    code = diagnostic.get("reasonCode") if isinstance(diagnostic, dict) else None
                    if not _result_valid(outcome):
                        break
                    if op == "headless_finish" and req["result"] != outcome:
                        return {"ok": False, "code": "headless_result_changed"}
                    if attempt["state"] == "claimed":
                        if op != "headless_finish":
                            return {"ok": True, "active": False, **dsh_sandbox_status(service, role)}
                        try:
                            code = _hold_finalized_lease(service, attempt, lease)
                        finally:
                            _remember_runner_report(service, role, cli_identity, advertised=identity_advertised,
                                                    observed_at=observed_at)
                    elif not public_reason(code) and attempt["state"] == "needs_verification":
                        branch = service.branch(attempt["task_id"], role)
                        if (branch.get("current_attempt") == attempt["attempt_no"]
                                and branch.get("blocker") == "headless_coordinator_interrupted"):
                            code = branch["blocker"]
                    if not public_reason(code):
                        break
                    return {"ok": True, "state": "blocked", "code": code,
                            **(dsh_sandbox_status(service, role) if op == "headless_status" else {})}
                overdue = _lease_remaining_sec(lease) <= 0.0
                stop_readback = (op == "headless_finish" and lease.get("state") == "issued"
                                 and (attempt["state"] == "needs_verification"
                                      or (attempt["state"] == "claimed" and overdue)))
                if not stop_readback and (attempt["state"] != "claimed" or lease["state"] != "issued" or overdue):
                    break
                if op == "headless_finish":
                    result = req["result"]
                    if not _result_valid(result):
                        return {"ok": False, "code": "headless_result_unverified"}
                    result_identity = result.get("cliIdentity")
                    if ((result["outcome"] == "completed" or result_identity is not None)
                            and result_identity != lease.get("cliIdentity")):
                        return {"ok": False, "code": "headless_cli_identity_unverified"}
                if op == "headless_status":
                    try:
                        active = _active(service, deployment, attempt)
                    except DomainError:
                        active = False
                    if active:
                        lease_runner = lease.get("runnerInstanceId")
                        if not (lease_runner and runner_instance_id and lease_runner != runner_instance_id):
                            _touch_heartbeat(service, run_id)
                            if "liveProgress" in req:
                                clean_progress = _sanitize_live_progress(req.get("liveProgress"))
                                if clean_progress is not None:
                                    _store_live_progress(service, run_id, clean_progress)
                        _remember_runner_report(service, role, cli_identity, advertised=identity_advertised,
                                                observed_at=observed_at)
                        _remember_models(service, role, catalog, efforts, selection_digest)
                    else:
                        clear_live_progress(service, run_id)
                    return {"ok": True, "active": active, **dsh_sandbox_status(service, role)}
                try:
                    if stop_readback:
                        # Late results attest stopping only, without pinning or handback.
                        code = "headless_result_overdue" if overdue else "headless_coordinator_interrupted"
                        event = "headless.stop_readback"
                    else:
                        try:
                            active = _active(service, deployment, attempt)
                        except DomainError:
                            active = False
                        if active:
                            return _finish(service, runtime, caller, attempt, lease, result)
                        leaf_task = service.store.row("tasks", task_id=attempt["task_id"])
                        if (isinstance(leaf_task, dict)
                                and leaf_task.get("cancel_state") == "requested"
                                and leaf_task.get("cancel_reason") == "pool_card_retry_requested"):
                            code, event = "pool_card_retry_requested", "headless.card_retry_stopped"
                        else:
                            code, event = "headless_interrupted_hold", "headless.job_held"
                    held = _record(service, attempt, {**lease, "state": "failed", "result": result,
                                                     "diagnostic": {"reasonCode": code}}, event)
                    service._hold_manual_worktree(held, reason_code=code)
                    return {"ok": True, "state": "blocked", "code": code}
                finally:
                    # Renew liveness after a slow finish; identity ages from receipt,
                    # and replaying an already finalized lease never renews it.
                    _live_progress_table(service).pop(run_id, None)
                    _remember_runner_report(service, role, cli_identity, advertised=identity_advertised,
                                            observed_at=observed_at)
            return {"ok": False, "code": "headless_run_stale",
                    **(dsh_sandbox_status(service, role) if op == "headless_status" else {})}
    except (DomainError, EndpointError, IntentError) as error:
        return {"ok": False, "code": error.code}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
        return {"ok": False, "code": "headless_storage_unavailable"}
