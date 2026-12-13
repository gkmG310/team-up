"""Phase 3 Zero-CLI self-service operations engine for Team up six-host deployments.

All functions in this module are pure or read-only inspection/planning helpers:
- Never weakens Windows High IL / UAC / ACL boundaries.
- Never touches unrelated desktop sessions, ``explorer.exe``, or system processes.
- Never leaks plaintext secrets, connection proofs, tokens, or raw keys into
  read-only status cards or host self-check outputs.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
import ctypes
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import sys
import tempfile
import time
from typing import Any

if os.name == "nt":
    from ctypes import wintypes
else:
    wintypes = None

ALL_HOSTS: tuple[str, ...] = (
    "codex",
    "antigravity",
    "opencode",
    "kimicode",
    "kimiwork",
    "dsh",
)
OPTIONAL_HOSTS: tuple[str, ...] = ("zcode",)
EXTENDED_HOSTS: tuple[str, ...] = ALL_HOSTS + OPTIONAL_HOSTS

RETIREMENT_PHASES: tuple[str, ...] = (
    "stop_plugin_components",
    "stop_services",
    "stop_child_pids",
    "seal_worktrees",
    "rename_to_retired",
)

_TAG_RE = re.compile(r"^[a-f0-9]{8}$")
_DIR_TAG_RE = re.compile(
    r"^TeamUpR9Six(?:Prod|Test)(?:Prep)?-([a-fA-F0-9]{8})(?:-retired(?:-[^-]+)*)?$",
    re.IGNORECASE,
)
_KEY_TAG_RE = re.compile(
    r"(?:^|[-_\\])([a-fA-F0-9]{8})(?:-(?:retired(?:-[^-]+)*|svc|pipe))*$",
    re.IGNORECASE,
)

_SYSTEM_PROCESS_NAMES: frozenset[str] = frozenset({
    "system",
    "idle",
    "system idle process",
    "explorer.exe",
    "svchost.exe",
    "services.exe",
    "lsass.exe",
    "csrss.exe",
    "smss.exe",
    "wininit.exe",
    "winlogon.exe",
    "dwm.exe",
    "conhost.exe",
    "taskmgr.exe",
    "fontdrvhost.exe",
    "sihost.exe",
    "ctfmon.exe",
    "runtimebroker.exe",
})

_SECRET_KV_RE = re.compile(
    r"(?i)\b(token|tokens|secret|password|passwd|credential|connectionproof|runnerproof|"
    r"bridge_token|key_material|private_key|hmac|signature|authorization|bearer|"
    r"api_?key|openai_api_key|anthropic_api_key|access_token|refresh_token|id_token|"
    r"auth_token|session_token|oauth(?:_token)?|cookies?)"
    r"(\s*[:=]\s*|\s+)([^\s\"';,\]\}]+|\"[^\"]*\"|'[^']*')"
)
_SECRET_FLAG_RE = re.compile(
    r"(?i)(--?(?:token|secret|password|credential|proof|key-material|runner-proof|"
    r"connection-proof|bridge-token|api-key))\s+(?:\"[^\"]*\"|'[^']*'|[^\s]+)"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{8,}")
_PROVIDER_KEY_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_\-]{12,}|gh[pousr]_[A-Za-z0-9_]{16,}|"
    r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,})\b"
)
_LONG_HEX_SECRET_RE = re.compile(r"\b[a-fA-F0-9]{64,}\b")


def _redact_text(value: Any) -> str:
    """Redact tokens, proofs, passwords, API keys, and raw secret hex blobs from text."""
    if value is None:
        return ""
    text = str(value)
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    text = _SECRET_FLAG_RE.sub(r"\1 [REDACTED]", text)
    text = _SECRET_KV_RE.sub(r"\1\2[REDACTED]", text)
    text = _PROVIDER_KEY_RE.sub("[REDACTED_KEY]", text)
    text = _LONG_HEX_SECRET_RE.sub("[REDACTED_HEX]", text)
    return text


def _normalize_win_path(value: str) -> str:
    """Normalize Windows paths for case-insensitive containment checks."""
    cleaned = str(value or "").strip().strip('"').strip("'")
    if not cleaned:
        return ""
    cleaned = cleaned.replace("/", "\\")
    while "\\\\" in cleaned[2:]:
        cleaned = cleaned[:2] + cleaned[2:].replace("\\\\", "\\")
    return cleaned.rstrip("\\").lower()


def _extract_tag_from_key(key: str) -> str | None:
    """Extract an 8-hex pilot tag from a directory, pipe, key name, or deployment ID."""
    text = str(key or "").strip()
    if not text:
        return None
    dir_match = _DIR_TAG_RE.fullmatch(text)
    if dir_match:
        return dir_match.group(1).lower()
    key_match = _KEY_TAG_RE.search(text)
    if key_match:
        return key_match.group(1).lower()
    return None


def _collect_used_tags(program_data: Path, existing_keys: Iterable[str] | None) -> set[str]:
    """Collect all in-use, staged, or retired 8-hex tags from ProgramData and key names."""
    used: set[str] = set()
    root = Path(program_data)
    if root.exists() and root.is_dir():
        try:
            for entry in root.iterdir():
                match = _DIR_TAG_RE.fullmatch(entry.name)
                if match:
                    used.add(match.group(1).lower())
        except OSError:
            pass
    if existing_keys is not None:
        for key in existing_keys:
            extracted = _extract_tag_from_key(str(key))
            if extracted:
                used.add(extracted)
    return used


def allocate_unique_tag(
    program_data: Path,
    preferred_tag: str = "",
    existing_keys: set[str] | None = None,
    *,
    max_attempts: int = 256,
) -> str:
    """Allocate a lowercase 8-hex tag that never collides with ProgramData or existing keys."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    used = _collect_used_tags(Path(program_data), existing_keys)
    candidate = str(preferred_tag or "").strip().lower()
    if candidate and _TAG_RE.fullmatch(candidate) and candidate not in used:
        return candidate
    for _ in range(max_attempts):
        generated = secrets.token_hex(4).lower()
        if generated not in used:
            return generated
    raise RuntimeError("Unable to allocate a unique 8-hex pilot tag within max_attempts.")


def _proc_field(proc: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in proc and proc[name] is not None:
            return proc[name]
    lower_map = {str(k).lower(): v for k, v in proc.items()}
    for name in names:
        val = lower_map.get(name.lower())
        if val is not None:
            return val
    return None


def _references_root(text: str, norm_root: str, _root_name_lower: str = "") -> bool:
    """Check whether an executable path or command line targets this exact deployment root."""
    if not text or not norm_root:
        return False
    norm_text = text.replace("/", "\\").lower()
    while "\\\\" in norm_text[2:]:
        norm_text = norm_text[:2] + norm_text[2:].replace("\\\\", "\\")
    idx = norm_text.find(norm_root)
    while idx != -1:
        start_ok = idx == 0 or norm_text[idx - 1] in ('"', "'", " ", "\t", "=", ";", ",")
        end_idx = idx + len(norm_root)
        end_ok = end_idx == len(norm_text) or norm_text[end_idx] in ("\\", '"', "'", " ", "\t", ";", ",")
        if start_ok and end_ok:
            return True
        idx = norm_text.find(norm_root, idx + 1)
    return False


def _classify_component(name_lower: str, cmd_lower: str, exe_lower: str, has_dsh_listener: bool) -> tuple[str, str]:
    """Return (component_kind, shutdown_phase) for a verified root-scoped lock holder."""
    if "desktop_supervisor.py" in cmd_lower:
        return "desktop_supervisor", "stop_plugin_components"
    if "headless_desktop.py" in cmd_lower:
        return "headless_desktop", "stop_plugin_components"
    if "kimi_board.py" in cmd_lower:
        return "kimi_board", "stop_plugin_components"
    if "approval_window.py" in cmd_lower:
        return "approval_window", "stop_plugin_components"
    if "opencode_pipe_entry.py" in cmd_lower:
        return "opencode_pipe", "stop_plugin_components"
    if "dsh_shared_mcp_entry.py" in cmd_lower:
        return "dsh_mcp", "stop_plugin_components"
    if has_dsh_listener or "dsh-host-bridge" in cmd_lower or "dsh_bridge" in cmd_lower or "dsh-runtime" in cmd_lower:
        return "dsh_bridge", "stop_plugin_components"
    if "shared_service.py" in cmd_lower:
        return "service_worker", "stop_services"
    if "opencode-cli" in name_lower or "opencode-cli" in exe_lower or "opencode-cli" in cmd_lower:
        return "opencode_cli", "stop_child_pids"
    return "child_process", "stop_child_pids"


def plan_retirement(
    deployment_root: Path,
    running_processes: list[dict],
    active_listeners: list[dict] | None = None,
    *,
    bridge_port: int | None = None,
) -> dict[str, Any]:
    """Inspect processes and TCP listeners to build a safe, ordered retirement plan.

    Explicitly ignores ``explorer.exe``, system processes, and processes outside
    ``deployment_root`` so unrelated desktop sessions are never touched.
    """
    root_path = Path(deployment_root)
    root_str = str(PureWindowsPath(str(root_path)))
    norm_root = _normalize_win_path(root_str)
    root_name = PureWindowsPath(root_str).name
    root_name_lower = root_name.lower()
    tag_match = _DIR_TAG_RE.fullmatch(root_name)
    tag = tag_match.group(1).lower() if tag_match else ""
    retired_name = f"{root_name}-retired"
    retired_path = str(PureWindowsPath(str(root_path.parent)) / retired_name)

    listeners_by_pid: dict[int, list[dict[str, Any]]] = {}
    dsh_listener_pids: set[int] = set()
    for listener in active_listeners or []:
        if not isinstance(listener, Mapping):
            continue
        raw_pid = _proc_field(listener, "OwningProcess", "ProcessId", "pid")
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if pid <= 4:
            continue
        port = _proc_field(listener, "LocalPort", "port", "local_port")
        addr = str(_proc_field(listener, "LocalAddress", "local_address", "address") or "127.0.0.1")
        role_hint = str(_proc_field(listener, "role", "component", "kind") or "").lower()
        root_hint = str(_proc_field(listener, "deployment_root", "root") or "")
        tag_hint = str(_proc_field(listener, "tag") or "").strip().lower()
        dep_hint = str(_proc_field(listener, "deployment_id", "deploymentId") or "")
        port_num = int(port) if isinstance(port, (int, str)) and str(port).isdigit() else None
        entry = {
            "pid": pid,
            "localAddress": addr,
            "localPort": port_num if port_num is not None else port,
            "role": role_hint or None,
        }
        listeners_by_pid.setdefault(pid, []).append(entry)

        matches_root = bool(root_hint and _references_root(root_hint, norm_root))
        matches_tag = bool(
            tag
            and (
                tag_hint == tag
                or (root_hint and root_hint.strip().lower() == tag)
                or (dep_hint and _extract_tag_from_key(dep_hint) == tag)
            )
        )
        matches_port = bool(bridge_port is not None and port_num is not None and port_num == int(bridge_port))
        if matches_root or matches_tag or matches_port:
            dsh_listener_pids.add(pid)

    lock_holders: list[dict[str, Any]] = []
    plugin_targets: list[dict[str, Any]] = []
    service_targets: list[dict[str, Any]] = []
    child_pid_targets: list[dict[str, Any]] = []
    ignored_count = 0

    for proc in running_processes or []:
        if not isinstance(proc, Mapping):
            continue
        raw_pid = _proc_field(proc, "ProcessId", "pid", "Id")
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        name = str(_proc_field(proc, "Name", "name", "ProcessName") or "").strip()
        name_lower = name.lower()
        exe = str(_proc_field(proc, "ExecutablePath", "executable_path", "Path") or "").strip()
        cmd = str(_proc_field(proc, "CommandLine", "command_line") or "").strip()
        session_id = _proc_field(proc, "SessionId", "session_id")

        if pid <= 4 or name_lower in _SYSTEM_PROCESS_NAMES:
            ignored_count += 1
            continue

        exe_matches = _references_root(exe, norm_root, root_name_lower)
        cmd_matches = _references_root(cmd, norm_root, root_name_lower)
        tag_matches = bool(tag and f"teamup-r9-six-{tag}" in cmd.lower())
        dsh_listener_match = pid in dsh_listener_pids

        if not (exe_matches or cmd_matches or tag_matches or dsh_listener_match):
            ignored_count += 1
            continue

        component, phase = _classify_component(
            name_lower, cmd.lower(), exe.lower(), dsh_listener_match
        )
        proc_listeners = listeners_by_pid.get(pid, [])
        holder = {
            "pid": pid,
            "name": name or "unknown",
            "component": component,
            "phase": phase,
            "sessionId": session_id,
            "executablePath": exe,
            "commandLineRedacted": _redact_text(cmd),
            "listeners": proc_listeners,
        }
        lock_holders.append(holder)
        if phase == "stop_plugin_components":
            plugin_targets.append(holder)
        elif phase == "stop_services":
            service_targets.append(holder)
        else:
            child_pid_targets.append(holder)

    services = ["TeamUpSigner", "TeamUpCoordinator"]
    scheduled_tasks = ["TeamUpApproval", "TeamUpDesktop"]

    steps = [
        {
            "phase": "stop_plugin_components",
            "description": "Stop desktop board, headless runner, DSH bridge listener, and plugin stdio helpers for this deployment.",
            "targets": plugin_targets,
            "bridgeStopSignal": str(PureWindowsPath(root_str) / "public" / "dsh-runtime" / "stop"),
        },
        {
            "phase": "stop_services",
            "description": "Stop TeamUpSigner and TeamUpCoordinator SCM services cleanly and disable TeamUpApproval task.",
            "services": services,
            "scheduledTasks": scheduled_tasks,
            "workerProcesses": service_targets,
        },
        {
            "phase": "stop_child_pids",
            "description": "Terminate remaining deployment-scoped child CLI/worker processes holding worktree or archive locks.",
            "pids": [item["pid"] for item in child_pid_targets],
            "targets": child_pid_targets,
        },
        {
            "phase": "seal_worktrees",
            "description": "Revoke worktree write ACLs and verify closeout seal before archiving.",
            "configDir": str(PureWindowsPath(root_str) / "private"),
            "helperAction": "closeout-seal",
        },
        {
            "phase": "rename_to_retired",
            "description": "Archive the deployment root cleanly to its -retired directory.",
            "sourceRoot": root_str,
            "retiredRoot": retired_path,
        },
    ]

    return {
        "deploymentRoot": root_str,
        "retiredRoot": retired_path,
        "tag": tag,
        "orderedPhases": list(RETIREMENT_PHASES),
        "steps": steps,
        "stop_plugin_components": steps[0],
        "stop_services": steps[1],
        "stop_child_pids": steps[2],
        "seal_worktrees": steps[3],
        "rename_to_retired": steps[4],
        "lockHolders": lock_holders,
        "ignoredProcessCount": ignored_count,
    }


def _check_single_host(host: str, cfg: Any) -> dict[str, str]:
    """Validate one host configuration in read-only mode without leaking secrets."""
    if cfg is None or cfg is False:
        return {
            "status": "missing",
            "reason": f"{host} configuration is absent.",
            "suggestedAction": f"Run TeamUpOps.ps1 -Action Install or preload {host} configuration.",
        }
    if not isinstance(cfg, Mapping) or len(cfg) == 0:
        return {
            "status": "missing",
            "reason": f"{host} configuration is empty or unreadable.",
            "suggestedAction": f"Re-publish preload configuration for {host}.",
        }
    if cfg.get("present") is False or cfg.get("exists") is False or cfg.get("missing") is True:
        return {
            "status": "missing",
            "reason": _redact_text(cfg.get("reason")) or f"{host} configuration file was not found.",
            "suggestedAction": _redact_text(cfg.get("suggestedAction"))
            or f"Install or preload {host} host integration.",
        }

    issues: list[str] = []
    if cfg.get("error"):
        issues.append(_redact_text(cfg["error"]))
    if cfg.get("needs_attention") is True:
        issues.append(_redact_text(cfg.get("reason")) or f"{host} requires attention")
    if cfg.get("valid") is False:
        issues.append(f"{host} configuration failed validation")
    if cfg.get("pin_ok") is False or cfg.get("pinOk") is False:
        issues.append(f"{host} binary or manifest pin mismatch")
    if cfg.get("pipe_ok") is False or cfg.get("pipeOk") is False or cfg.get("reachable") is False:
        issues.append(f"{host} coordinator pipe is not reachable")
    if cfg.get("binding_verified") is False or cfg.get("verified") is False:
        issues.append(f"{host} session binding has not been verified")
    if cfg.get("disabled") is True or cfg.get("enabled") is False:
        issues.append(f"{host} plugin is disabled")

    if cfg.get("unverified") is True and not (
        cfg.get("error") or cfg.get("valid") is False or cfg.get("disabled") is True or cfg.get("enabled") is False
    ):
        return {
            "status": "unverified",
            "reason": _redact_text(cfg.get("reason")) or f"{host} status not locally verified.",
            "suggestedAction": _redact_text(cfg.get("suggestedAction")) or "none",
        }

    if host == "dsh":
        guard = cfg.get("guard")
        bridge = cfg.get("bridge")
        if isinstance(guard, Mapping):
            if guard.get("sharedLedgerPilot") is not True:
                issues.append("DSH sharedLedgerPilot guard is not enabled")
            if not guard.get("targetSessionId"):
                issues.append("DSH targetSessionId is missing")
        if isinstance(bridge, Mapping) and bridge.get("tls_required") is False:
            issues.append("DSH bridge TLS requirement is disabled")
        if cfg.get("bridge_running") is False:
            issues.append("DSH bridge listener is not running")
    elif host == "opencode":
        plugins = cfg.get("plugins")
        if isinstance(plugins, list):
            if not plugins:
                return {
                    "status": "missing",
                    "reason": "opencode plugins list is empty.",
                    "suggestedAction": "Apply preloaded opencode-config.json.",
                }
            first_opts = plugins[0].get("options") if isinstance(plugins[0], Mapping) else None
            if isinstance(first_opts, Mapping) and first_opts.get("enabled") is False:
                issues.append("OpenCode plugin option is disabled")
    elif host == "codex":
        if cfg.get("acceptor_registered") is False or cfg.get("registered") is False:
            issues.append("Codex independent acceptor is not registered")

    if issues:
        default_action = {
            "dsh": "Enable the Team up DSH plugin component and run TeamUpOps.ps1 -Action Heal.",
            "opencode": "Reload OpenCode with preloaded opencode-config.json and verify pipe connectivity.",
            "antigravity": "Import teamupagr9pilot extension and verify coordinator pipe.",
            "kimicode": "Register Kimi Code plugin manifest and check CLI pin.",
            "kimiwork": "Register raw Kimi Work manifest via official personal-market command.",
            "codex": "Verify TeamUpSigner service and Codex acceptor key registration.",
            "zcode": "Verify Z-Code executable, zcode.cjs and bundled provider config SHA-256 pins and runner enrollment.",
        }[host]
        return {
            "status": "needs_attention",
            "reason": "; ".join(issues),
            "suggestedAction": _redact_text(cfg.get("suggestedAction")) or default_action,
        }

    return {
        "status": "ready",
        "reason": _redact_text(cfg.get("reason")) or f"{host} configuration verified.",
        "suggestedAction": "none",
    }


def host_self_check(host_configs: dict) -> dict[str, Any]:
    """Validate read-only readiness across the 6 baseline hosts and any configured opt-in hosts."""
    configs = host_configs if isinstance(host_configs, Mapping) else {}
    hosts_to_check = list(ALL_HOSTS) + [h for h in OPTIONAL_HOSTS if h in configs and configs.get(h) is not None]
    hosts_result: dict[str, dict[str, str]] = {}
    counts = {"ready": 0, "needs_attention": 0, "missing": 0, "unverified": 0}
    for host in hosts_to_check:
        entry = _check_single_host(host, configs.get(host))
        hosts_result[host] = entry
        status_key = entry["status"] if entry["status"] in counts else "unverified"
        counts[status_key] += 1
    total = len(hosts_to_check)
    return {
        "hosts": hosts_result,
        "summary": {
            "ready": counts["ready"],
            "needs_attention": counts["needs_attention"],
            "missing": counts["missing"],
            "unverified": counts["unverified"],
            "total": total,
            "all_ready": counts["ready"] == total,
        },
    }


def _sanitize_mapping(obj: Mapping[str, Any]) -> dict[str, Any]:
    """Shallow-to-deep redaction helper for status card fields."""
    sensitive_keys = frozenset({
        "token", "tokens", "secret", "password", "passwd", "credential",
        "connectionproof", "runnerproof", "bridge_token", "key_material",
        "private_key", "hmac", "signature", "authorization", "apikey", "api_key",
        "openai_api_key", "anthropic_api_key", "access_token", "refresh_token",
        "id_token", "auth_token", "session_token", "oauth", "cookie", "cookies",
    })
    sensitive_suffixes = ("_api_key", "_apikey", "_token", "_secret", "_password", "_cookie", "_cookies")
    cleaned: dict[str, Any] = {}
    for key, val in obj.items():
        key_str = str(key)
        key_low = key_str.lower()
        if key_low in sensitive_keys or key_low.endswith(sensitive_suffixes):
            cleaned[key_str] = "[REDACTED]"
        elif isinstance(val, Mapping):
            cleaned[key_str] = _sanitize_mapping(val)
        elif isinstance(val, list):
            cleaned[key_str] = [
                _sanitize_mapping(item) if isinstance(item, Mapping) else _redact_text(item)
                for item in val
            ]
        elif isinstance(val, (bool, int, float)) or val is None:
            cleaned[key_str] = val
        else:
            cleaned[key_str] = _redact_text(val)
    return cleaned


def _win32_query_scm_service(name: str) -> str | None:
    """Read-only Medium-IL Win32 SCM QueryServiceStatus helper."""
    if os.name != "nt" or not name:
        return None
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    except OSError:
        return None

    class _SERVICE_STATUS(ctypes.Structure):
        _fields_ = [
            ("dwServiceType", wintypes.DWORD),
            ("dwCurrentState", wintypes.DWORD),
            ("dwControlsAccepted", wintypes.DWORD),
            ("dwWin32ExitCode", wintypes.DWORD),
            ("dwServiceSpecificExitCode", wintypes.DWORD),
            ("dwCheckPoint", wintypes.DWORD),
            ("dwWaitHint", wintypes.DWORD),
        ]

    advapi32.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    advapi32.OpenSCManagerW.restype = wintypes.HANDLE
    advapi32.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
    advapi32.OpenServiceW.restype = wintypes.HANDLE
    advapi32.QueryServiceStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(_SERVICE_STATUS)]
    advapi32.QueryServiceStatus.restype = wintypes.BOOL
    advapi32.CloseServiceHandle.argtypes = [wintypes.HANDLE]
    advapi32.CloseServiceHandle.restype = wintypes.BOOL

    mgr = advapi32.OpenSCManagerW(None, None, 0x0001)
    if not mgr:
        return None
    try:
        svc = advapi32.OpenServiceW(mgr, name, 0x0004)
        if not svc:
            return None
        try:
            st = _SERVICE_STATUS()
            if not advapi32.QueryServiceStatus(svc, ctypes.byref(st)):
                return None
            return {
                1: "Stopped",
                2: "StartPending",
                3: "StopPending",
                4: "Running",
                5: "ContinuePending",
                6: "PausePending",
                7: "Paused",
            }.get(int(st.dwCurrentState), f"Unknown({int(st.dwCurrentState)})")
        finally:
            advapi32.CloseServiceHandle(svc)
    finally:
        advapi32.CloseServiceHandle(mgr)


_CLI_ERROR_LABELS = {
    "binary_missing": "未找到 CLI 程序",
    "pin_mismatch": "CLI SHA-256 校验未通过",
    "asar_pin_mismatch": "CLI 伴随文件 SHA-256 校验未通过",
    "cli_untrusted_path": "CLI 安装路径校验未通过",
    "cli_permission_denied": "无法读取 CLI 以完成校验",
    "cli_probe_error": "CLI 校验暂不可用",
    "signature_invalid": "CLI 官方签名校验未通过",
    "cli_incompatible_flags": "CLI 缺少 Team up 所需参数",
    "repin_required": "CLI 伴随文件已变化，待确认信任",
    "sandbox_unhealthy": "宿主沙箱预检未通过（已自动摘除）",
}
_CLI_TRUST_MODES = frozenset({"pinned_sha256", "authenticode_publisher", "re_pinned_high_il"})


def _cli_host_config(item: Mapping[str, Any], ready_reason: str) -> dict[str, Any]:
    if item["status"] == "ready":
        return {"present": True, "reason": ready_reason}
    error_code = item["errorCode"]
    config = {"present": True, "needs_attention": True,
              "reason": _CLI_ERROR_LABELS[error_code]}
    if error_code == "sandbox_unhealthy":
        config["suggestedAction"] = "Check whether Codex MXC can start PowerShell from the Team Up desktop runner."
    return config

def cli_version_label(value: Any) -> str:
    if isinstance(value, str) and re.fullmatch(
        r"v?[0-9]{1,5}(?:\.[0-9]{1,6}){1,3}(?:-(?:alpha|beta|rc)(?:\.[0-9]{1,4}){0,2})?", value,
    ):
        return value
    return ""


def sanitize_cli_health(raw: Any) -> dict[str, Any]:
    """Return an allowlist-filtered, redacted CLI health snapshot with no raw error paths."""
    if not isinstance(raw, Mapping) or raw.get("schema") != "teamup.cli_health.v1":
        return {}
    raw_roles = raw.get("roles")
    if not isinstance(raw_roles, Mapping) or not raw_roles:
        return {}
    roles_out: dict[str, dict[str, Any]] = {}
    for role in EXTENDED_HOSTS:
        item = raw_roles.get(role)
        if (role == "kimiwork" or not isinstance(item, Mapping)
                or item.get("configured", True) is not True or type(item.get("pinVerified")) is not bool):
            continue
        pin_verified = item["pinVerified"]
        cache_strategy = item.get("cacheStrategy")
        if cache_strategy not in ("task_scoped_session_reuse", "static_prefix"):
            cache_strategy = ""
        code = item.get("errorCode")
        reported_error = bool(code or item.get("error"))
        err_code = code if isinstance(code, str) and code in _CLI_ERROR_LABELS else "cli_probe_error"
        version = cli_version_label(item.get("version"))
        pinned_version = cli_version_label(item.get("pinnedVersion"))

        # Legacy reports used the pinned version even when the file failed its
        # pin. Only the matching pin makes that version valid for the CLI row.
        legacy = "status" not in item and "trustMode" not in item
        trust_mode = "pinned_sha256" if legacy and pin_verified else item.get("trustMode")
        raw_status = "ready" if legacy and pin_verified else item.get("status")
        ready = (raw_status == "ready" and isinstance(trust_mode, str)
                 and trust_mode in _CLI_TRUST_MODES and not reported_error
                 and (trust_mode != "pinned_sha256" or pin_verified))
        needs_review = raw_status == "needs_review" and err_code == "repin_required" and trust_mode is None
        status = "ready" if ready else "needs_review" if needs_review else "unavailable"
        if legacy and not pin_verified:
            pinned_version, version = pinned_version or version, ""
        availability = "pin_verified_on_demand" if ready and trust_mode == "pinned_sha256" else (
            "trusted_on_demand" if ready else status
        )
        roles_out[role] = {
            "configured": True,
            "pinVerified": pin_verified,
            "status": status,
            "trustMode": trust_mode if ready else None,
            "availability": availability,
            "mode": "headless_cli_on_demand",
            "cacheStrategy": cache_strategy,
            "version": version,
            **({"pinnedVersion": pinned_version} if pinned_version else {}),
            **({"errorCode": err_code} if not ready else {}),
        }
    if not roles_out:
        return {}
    checked_at = raw.get("checkedAt")
    safe_checked = float(checked_at) if type(checked_at) in (int, float) and 0 < checked_at < 10**12 else 0.0
    dep_id = raw.get("deploymentId")
    if not isinstance(dep_id, str) or not re.fullmatch(r"DEP-SIX-(?:TEST|PROD)-[a-f0-9]{8}", dep_id):
        dep_id = ""
    return {
        "schema": "teamup.cli_health.v1",
        "deploymentId": dep_id,
        "checkedAt": safe_checked,
        "cliCount": len(roles_out),
        "verifiedCount": sum(v["status"] == "ready" for v in roles_out.values()),
        "roles": roles_out,
    }


def _read_cli_health_snapshot(deployment_id: str = "", cli_health_path: Path | None = None) -> dict[str, Any] | None:
    safe_dep = re.sub(r"[^A-Za-z0-9._-]", "_", str(deployment_id or "local").strip() or "local")
    path = cli_health_path if cli_health_path is not None else Path(tempfile.gettempdir()) / "teamup-workbench" / f"cli-health-{safe_dep}.json"
    try:
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            payload = stream.read(65537)
        if len(payload) > 65536:
            return None
        raw = json.loads(payload)
        if not isinstance(raw, dict) or raw.get("schema") != "teamup.cli_health.v1":
            return None
        checked_at = raw.get("checkedAt")
        now = time.time()
        if (
            type(checked_at) not in (int, float)
            or not now - 180.0 <= checked_at <= now
        ):
            return None
        if deployment_id and raw.get("deploymentId") != deployment_id:
            return None
        sanitized = sanitize_cli_health(raw)
        if not sanitized or not sanitized.get("roles"):
            return None
        return sanitized
    except (OSError, ValueError, RecursionError):
        return None


def probe_local_ops_state(
    shared_config_dir: Path | None,
    *,
    deployment_id: str = "",
    cli_health_path: Path | None = None,
    service_querier: Any = None,
) -> dict[str, Any]:
    """Read-only local Medium-IL probe of SCM services, deployment host configs, and CLI health.

    Does not inspect kernel file handles (``locks_verified`` remains ``False``).
    """
    querier = service_querier if callable(service_querier) else _win32_query_scm_service
    coord_state = querier("TeamUpCoordinator")
    signer_state = querier("TeamUpSigner")
    services_verified = coord_state is not None and signer_state is not None
    services_ok = coord_state == "Running" and signer_state == "Running"

    cli_health = _read_cli_health_snapshot(deployment_id, cli_health_path=cli_health_path)
    cli_roles = (cli_health or {}).get("roles") if isinstance((cli_health or {}).get("roles"), dict) else {}

    pub = Path(shared_config_dir) if shared_config_dir is not None else None
    artifact_checks: dict[str, bool] = {}
    if pub is not None and pub.is_dir():
        artifact_checks = {
            "antigravity": (pub / "plugins" / "antigravity" / "teamupagr9pilot" / "plugin.json").is_file(),
            "kimicode": (pub / "plugins" / "kimicode" / "kimi.plugin.json").is_file(),
            "kimiwork": (pub / "plugins" / "kimiwork" / "kimi.plugin.json").is_file(),
            "dsh": (pub / "dsh-shared-config.json").is_file(),
            "opencode": (pub / "opencode-config.json").is_file(),
            "codex": (pub / "coordinator-client.json").is_file(),
        }

    host_configs: dict[str, dict[str, Any]] = {}
    for host in ALL_HOSTS:
        present = artifact_checks.get(host, False)
        cli_info = cli_roles.get(host) if isinstance(cli_roles.get(host), dict) else None
        if host == "codex":
            if signer_state is None:
                host_configs[host] = {"present": present, "unverified": True, "reason": "TeamUpSigner 状态待核验"}
            elif signer_state != "Running":
                host_configs[host] = {
                    "present": True,
                    "needs_attention": True,
                    "reason": f"TeamUpSigner 服务状态为 {signer_state}",
                }
            elif not present:
                host_configs[host] = {"present": False, "reason": "未检测到 coordinator-client.json"}
            elif cli_info is not None:
                host_configs[host] = _cli_host_config(cli_info, "本机 CLI 校验通过 · 无头+终验就绪")
            else:
                host_configs[host] = {"present": True, "unverified": True, "reason": "终验配置在位 · 无头 CLI 探活未就绪"}
        elif host == "kimiwork":
            if present:
                host_configs[host] = {"present": True, "reason": "桌面端已部署（人工协作交互）"}
            else:
                host_configs[host] = {"present": False, "reason": "未检测到 Kimi Work 桌面配置"}
        else:
            if not present:
                host_configs[host] = {"present": False, "reason": f"未检测到 {host} 部署配置"}
            elif cli_info is not None:
                host_configs[host] = _cli_host_config(cli_info, "本机 CLI 校验通过（按需无头待命）")
            else:
                host_configs[host] = {"present": True, "unverified": True, "reason": f"{host} 配置在位 · 无头 CLI 探活未就绪"}

    ag_plugin_status = None
    if pub is not None and re.fullmatch(r"TeamUpR9SixProd-[a-f0-9]{8}", pub.parent.name):
        from .antigravity_bridge import desktop_plugin_status

        try:
            ag_plugin_status = desktop_plugin_status(pub)
        except (OSError, ValueError, TypeError):
            ag_plugin_status = "antigravity_plugin_hooks_stale"
        if ag_plugin_status == "antigravity_plugin_hooks_stale":
            host_configs["antigravity"] = {
                "present": True, "needs_attention": True, "reason": ag_plugin_status,
            }
    hosts_verified = bool(pub is not None and pub.is_dir() and cli_health is not None and bool(cli_roles))
    zprofile = pub.parent / "zcode-profile" if pub is not None else None
    zprofile_exists = False
    if zprofile is not None and os.path.lexists(str(zprofile)):
        try:
            from . import cc_switch_engine
            cc_switch_engine._assert_no_reparse_ancestors(zprofile)
            zprofile_exists = zprofile.is_dir()
        except (OSError, PermissionError, ValueError):
            zprofile_exists = False
    if "zcode" in cli_roles or zprofile_exists:
        from . import model_probe

        zcli = cli_roles.get("zcode") if isinstance(cli_roles.get("zcode"), dict) else None
        verified = model_probe.read_verified_zcode_selection(zprofile) if zprofile_exists else None
        zmodel = _redact_text(verified[1]) if verified else ""
        if zcli is not None and zcli["status"] != "ready":
            host_configs["zcode"] = _cli_host_config(zcli, "")
        elif not verified:
            host_configs["zcode"] = {"present": True, "needs_attention": True, "reason": "隔离凭据待验证或需处理"}
        elif zcli is None:
            model_note = f"（{zmodel}）" if zmodel else ""
            host_configs["zcode"] = {
                "present": True,
                "unverified": True,
                "reason": f"Z-Code 凭据已验证{model_note} · 无头 CLI 探活未就绪",
            }
        else:
            model_note = f"（{zmodel}）" if zmodel else ""
            host_configs["zcode"] = {"present": True, "reason": f"本机 CLI 校验通过 · 隔离凭据已就绪{model_note}"}
    return {
        "deployment_id": deployment_id,
        "services_ok": services_ok if services_verified else False,
        "services_verified": services_verified,
        "hosts_verified": hosts_verified,
        "locks_verified": False,
        "services": {
            "TeamUpCoordinator": coord_state or "unverified",
            "TeamUpSigner": signer_state or "unverified",
        },
        "host_configs": host_configs,
        "antigravity_plugin_status": ag_plugin_status,
        "lock_holders": [],
        "cli_health": sanitize_cli_health(cli_health) if cli_health else {},
    }


def _normalize_host_summary_inputs(host_summary: Any) -> dict[str, dict[str, Any]]:
    """Convert either raw host_configs or precomputed host_self_check output into raw host_configs."""
    raw = (
        host_summary.get("hosts")
        if isinstance(host_summary, Mapping) and isinstance(host_summary.get("hosts"), Mapping)
        else host_summary
    )
    if not isinstance(raw, Mapping):
        return {}
    normalized: dict[str, dict[str, Any]] = {}
    for host, item in raw.items():
        if not isinstance(item, Mapping):
            continue
        if "present" in item or "status" not in item:
            normalized[str(host)] = dict(item)
            continue
        status = str(item.get("status") or "").strip().lower()
        reason = str(item.get("reason") or "")
        if status == "missing":
            normalized[str(host)] = {"present": False, "reason": reason}
        elif status == "needs_attention":
            normalized[str(host)] = {
                "present": True, "needs_attention": True, "reason": reason,
                "suggestedAction": item.get("suggestedAction"),
            }
        elif status == "unverified":
            normalized[str(host)] = {"present": True, "unverified": True, "reason": reason}
        elif status == "ready":
            normalized[str(host)] = {"present": True, "reason": reason}
        else:
            normalized[str(host)] = {"present": False, "needs_attention": True, "reason": reason or "状态未知"}
    return normalized


def build_ops_status_card(
    *,
    deployment_id: str,
    ledger_id: str,
    services_ok: bool,
    host_summary: dict,
    lock_holders: list[dict] | None = None,
    services_verified: bool | None = None,
    hosts_verified: bool | None = None,
    locks_verified: bool | None = None,
    probes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a redacted operational status card safe for Medium IL display and High IL prompts."""
    checked = host_self_check(_normalize_host_summary_inputs(host_summary))

    safe_locks: list[dict[str, Any]] = []
    for item in lock_holders or []:
        if not isinstance(item, Mapping):
            continue
        safe_item = _sanitize_mapping({
            "pid": item.get("pid", item.get("ProcessId")),
            "name": item.get("name", item.get("Name", "")),
            "component": item.get("component", "unknown"),
            "phase": item.get("phase", ""),
            "commandLineRedacted": item.get("commandLineRedacted", item.get("CommandLine", "")),
            "listeners": item.get("listeners", []),
        })
        safe_locks.append(safe_item)

    counts = checked["summary"]
    svc_verified = True if services_verified is None else bool(services_verified)
    hst_verified = svc_verified if hosts_verified is None else bool(hosts_verified)
    lck_verified = True if locks_verified is None else bool(locks_verified)
    if not svc_verified:
        if not services_ok:
            overall = "degraded"
            recommended = "Snapshot pipe is offline; verify TeamUpCoordinator and TeamUpSigner via TeamUpOps.ps1 -Action Status."
        else:
            overall = "unverified"
            recommended = "Board only verified read-only snapshot pipe; run TeamUpOps.ps1 -Action Status to inspect SCM services and processes."
    elif not services_ok:
        overall = "degraded"
        recommended = "Verify TeamUpCoordinator and TeamUpSigner via TeamUpOps.ps1 -Action Status and TeamUpServiceControl.ps1."
    elif safe_locks:
        overall = "locked"
        recommended = "Inspect lockHolders and run TeamUpOps.ps1 -Action Retire before new installation."
    elif not counts["all_ready"]:
        overall = "action_required"
        recommended = "Resolve needs_attention/missing hosts listed in hosts."
    elif not hst_verified:
        overall = "unverified"
        recommended = "Refresh the desktop host checks."
    else:
        overall = "healthy"
        recommended = "none"

    card: dict[str, Any] = {
        "schema": "teamup.ops.status.v1",
        "deploymentId": _redact_text(deployment_id),
        "ledgerId": _redact_text(ledger_id),
        "servicesOk": bool(services_ok),
        "servicesVerified": svc_verified,
        "hostsVerified": hst_verified,
        "locksVerified": lck_verified,
        "overallStatus": overall,
        "recommendedAction": recommended,
        "hosts": checked["hosts"],
        "hostCounts": counts,
        "lockHolders": safe_locks,
        "lockCount": len(safe_locks),
        "redacted": True,
        "displayMode": "medium_il_readonly",
    }
    if probes is not None:
        card["probes"] = _sanitize_mapping(probes)
    return card


def main(argv: list[str] | None = None) -> int:
    """Optional read-only CLI entrypoint invoked by TeamUpOps.ps1."""
    parser = argparse.ArgumentParser(description="Team up Phase 3 ops engine helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    alloc = sub.add_parser("allocate-tag")
    alloc.add_argument("--program-data", type=Path, required=True)
    alloc.add_argument("--preferred-tag", default="")
    alloc.add_argument("--existing-key", action="append", default=[])

    retire = sub.add_parser("plan-retirement")
    retire.add_argument("--deployment-root", type=Path, required=True)
    retire.add_argument("--input-json", type=Path, required=True)

    check = sub.add_parser("host-self-check")
    check.add_argument("--input-json", type=Path, required=True)

    args = parser.parse_args(argv)
    if args.cmd == "allocate-tag":
        tag = allocate_unique_tag(
            args.program_data,
            preferred_tag=args.preferred_tag,
            existing_keys=set(args.existing_key),
        )
        print(json.dumps({"tag": tag}))
        return 0
    if args.cmd == "plan-retirement":
        payload = json.loads(args.input_json.read_text(encoding="utf-8"))
        plan = plan_retirement(
            args.deployment_root,
            payload.get("running_processes") or [],
            payload.get("active_listeners"),
        )
        print(json.dumps(plan, ensure_ascii=False))
        return 0
    if args.cmd == "host-self-check":
        payload = json.loads(args.input_json.read_text(encoding="utf-8"))
        print(json.dumps(host_self_check(payload), ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
