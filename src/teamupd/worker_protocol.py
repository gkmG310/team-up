"""Team Up Open Worker Protocol v1.0 contract, manifest validator, and declarative loader.

Standardizes pull-based Desktop (Stdio MCP, e.g. Kimi Work) and Web (Remote MCP,
e.g. Gemini Web) workers using only the Python standard library.
"""
from __future__ import annotations

from collections.abc import Mapping
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "WORKER_PROTOCOL_VERSION",
    "SUPPORTED_TRANSPORTS",
    "RESERVED_PUSH_ROLES",
    "BUILTIN_PULL_WORKERS",
    "CORE_PULL_TOOLS",
    "WORKSPACE_SANDBOX_TOOLS",
    "validate_worker_manifest",
    "load_custom_pull_workers",
    "export_worker_protocol_spec",
]

WORKER_PROTOCOL_VERSION = "1.0"
SUPPORTED_TRANSPORTS: tuple[str, ...] = ("mcp_stdio", "mcp_remote")
RESERVED_PUSH_ROLES: frozenset[str] = frozenset((
    "codex",
    "antigravity",
    "kimicode",
    "opencode",
    "dsh",
    "zcode",
    "claude",
    "gemini",
    "codebuddy",
))
BUILTIN_PULL_WORKERS: tuple[str, ...] = ("kimiwork", "geminiweb")
CORE_PULL_TOOLS: tuple[str, ...] = (
    "teamup_wait_for_card",
    "teamup_list_cards",
    "teamup_heartbeat",
    "teamup_submit_card",
    "teamup_release_card",
)
WORKSPACE_SANDBOX_TOOLS: tuple[str, ...] = (
    "teamup_list_files",
    "teamup_read_file",
    "teamup_read_files_batch",
    "teamup_edit_file",
    "teamup_run_verify",
)

_ROLE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_DISPLAY_NAME_CHARS = 48
_MAX_HOMEPAGE_URL_CHARS = 512
_MAX_CONFIG_BYTES = 128 * 1024
_DARWIN_OS_ROOT_SYMLINKS = frozenset((Path("/var"), Path("/tmp"), Path("/etc")))
_PRIVATE_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_HEX_LABEL_RE = re.compile(r"^0x[0-9a-f]+$")
_NUM_OR_HEX_LABEL_RE = re.compile(r"^(?:[0-9]+|0x[0-9a-f]+)$")


def _is_symlink_or_reparse_point(path: Path, *, allow_darwin_os_ancestor: bool = False) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        if (
            allow_darwin_os_ancestor
            and sys.platform == "darwin"
            and getattr(st, "st_uid", -1) == 0
            and path in _DARWIN_OS_ROOT_SYMLINKS
        ):
            return False
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if file_attrs and (file_attrs & reparse_flag):
        return True
    return False


def _validate_safe_config_path(config_path: Path | str) -> Path:
    if not isinstance(config_path, (str, Path)):
        raise ValueError("invalid_config_path: must be a Path or str")
    raw = str(config_path)
    if not raw or not raw.strip() or "\x00" in raw or _CONTROL_CHARS_RE.search(raw):
        raise ValueError(f"invalid_config_path: {config_path!r}")
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise ValueError(f"invalid_config_path: UNC path not allowed: {raw!r}")

    path = Path(config_path)
    to_check = [path, *path.parents]
    for idx, candidate in enumerate(to_check):
        if candidate == candidate.parent:
            continue
        if _is_symlink_or_reparse_point(candidate, allow_darwin_os_ancestor=(idx > 0)):
            raise ValueError(f"invalid_config_path: symlink or reparse point not allowed: {candidate}")
    return path


def _validate_homepage_url(raw_url: object) -> str:
    if raw_url is None:
        return ""
    if not isinstance(raw_url, str):
        raise ValueError("invalid_homepage_url: must be a string")
    url = raw_url.strip()
    if not url:
        return ""
    if len(url) > _MAX_HOMEPAGE_URL_CHARS:
        raise ValueError(f"invalid_homepage_url: URL exceeds {_MAX_HOMEPAGE_URL_CHARS} characters")
    if _CONTROL_CHARS_RE.search(url) or any(ch.isspace() for ch in url):
        raise ValueError("invalid_homepage_url: control or whitespace characters not allowed")
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"invalid_homepage_url: only https:// URLs are allowed, got {url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("invalid_homepage_url: credentials in URL are not allowed")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid_homepage_url: invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"invalid_homepage_url: port out of range: {port!r}")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("invalid_homepage_url: hostname is required")
    if host == "localhost" or host.endswith(_PRIVATE_HOST_SUFFIXES):
        raise ValueError(f"invalid_homepage_url: private or local host not allowed: {host!r}")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if (
            not ip_obj.is_global
            or ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        ):
            raise ValueError(f"invalid_homepage_url: non-global IP host not allowed: {host!r}")
    else:
        if "." not in host:
            raise ValueError(f"invalid_homepage_url: single-label host not allowed: {host!r}")
        if re.fullmatch(r"[0-9.]+", host):
            raise ValueError(f"invalid_homepage_url: numeric IP variant not allowed: {host!r}")
        labels = host.split(".")
        if any(not _DNS_LABEL_RE.fullmatch(label) for label in labels):
            raise ValueError(f"invalid_homepage_url: invalid DNS hostname label: {host!r}")
        if any(_HEX_LABEL_RE.fullmatch(label) for label in labels):
            raise ValueError(f"invalid_homepage_url: hex IP variant not allowed: {host!r}")
        if labels[-1].isdigit() or all(_NUM_OR_HEX_LABEL_RE.fullmatch(label) for label in labels):
            raise ValueError(f"invalid_homepage_url: numeric/octal/hex IP variant not allowed: {host!r}")
    return url


def validate_worker_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Strictly validate a community custom pull-worker manifest and return a normalized dict."""
    if not isinstance(manifest, Mapping):
        raise ValueError("invalid_manifest: must be a mapping")

    raw_role = manifest.get("role")
    if not isinstance(raw_role, str) or _ROLE_RE.fullmatch(raw_role) is None:
        raise ValueError(
            f"invalid_role: must match ^[a-z][a-z0-9_-]{{1,31}}$, got {raw_role!r}"
        )
    if raw_role in RESERVED_PUSH_ROLES:
        raise ValueError(f"invalid_role: collides with reserved push role {raw_role!r}")

    raw_transport = manifest.get("transport")
    if not isinstance(raw_transport, str) or raw_transport not in SUPPORTED_TRANSPORTS:
        raise ValueError(
            f"invalid_transport: must be one of {SUPPORTED_TRANSPORTS}, got {raw_transport!r}"
        )

    raw_conc = manifest.get("maxConcurrency", 1)
    if isinstance(raw_conc, bool) or not isinstance(raw_conc, int) or not (1 <= raw_conc <= 4):
        raise ValueError(
            f"invalid_maxConcurrency: must be an int in 1..4 (bool rejected), got {raw_conc!r}"
        )

    raw_display = manifest.get("displayName", raw_role)
    if not isinstance(raw_display, str):
        raise ValueError("invalid_displayName: must be a string")
    if _CONTROL_CHARS_RE.search(raw_display):
        raise ValueError("invalid_displayName: control characters not allowed")
    display_name = raw_display.strip()[:_MAX_DISPLAY_NAME_CHARS].strip()
    if not display_name:
        raise ValueError("invalid_displayName: must be non-empty")

    raw_supports_code = manifest.get("supportsCodeWorktree", True)
    if not isinstance(raw_supports_code, bool):
        raise ValueError(
            f"invalid_supportsCodeWorktree: must be a bool, got {raw_supports_code!r}"
        )

    homepage_url = _validate_homepage_url(manifest.get("homepageUrl"))

    result: dict[str, Any] = {
        "role": raw_role,
        "displayName": display_name,
        "transport": raw_transport,
        "maxConcurrency": raw_conc,
        "supportsCodeWorktree": raw_supports_code,
    }
    if homepage_url:
        result["homepageUrl"] = homepage_url
    return result


def load_custom_pull_workers(
    config_path: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Safely load optional custom ``pullWorkers`` declarations from ``~/.teamup/hosts.json``.

    Returns ``(valid_workers_by_role, warnings)``. Malformed entries are skipped with
    warnings and never break built-in pull workers.
    """
    target = Path.home() / ".teamup" / "hosts.json" if config_path is None else config_path
    try:
        safe_path = _validate_safe_config_path(target)
    except ValueError as exc:
        return {}, [str(exc)]

    try:
        st = os.lstat(safe_path)
    except FileNotFoundError:
        return {}, []
    except OSError as exc:
        return {}, [f"cannot stat pullWorkers config: {exc}"]

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return {}, [f"invalid_config_path: not a regular file: {safe_path}"]
    if st.st_size > _MAX_CONFIG_BYTES:
        return {}, [f"pullWorkers config exceeds {_MAX_CONFIG_BYTES} bytes limit"]

    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(safe_path), open_flags)
    except OSError as exc:
        return {}, [f"cannot open pullWorkers config: {exc}"]

    try:
        st_fd = os.fstat(fd)
        if not stat.S_ISREG(st_fd.st_mode):
            return {}, [f"invalid_config_path: not a regular file: {safe_path}"]
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw_bytes = fh.read(_MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        return {}, [f"cannot read pullWorkers config: {exc}"]
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    if len(raw_bytes) > _MAX_CONFIG_BYTES:
        return {}, [f"pullWorkers config exceeds {_MAX_CONFIG_BYTES} bytes limit"]

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return {}, [f"invalid JSON in hosts.json: {exc}"]

    if not isinstance(payload, Mapping):
        return {}, ["hosts.json root must be a JSON object"]

    raw_pull_workers = payload.get("pullWorkers")
    if raw_pull_workers is None:
        return {}, []
    if not isinstance(raw_pull_workers, Mapping):
        return {}, ["pullWorkers must be a JSON object mapping role -> manifest"]

    valid: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for key, entry in raw_pull_workers.items():
        if not isinstance(key, str) or not isinstance(entry, Mapping):
            warnings.append(f"skipping pullWorker {key!r}: manifest must be an object")
            continue
        candidate = dict(entry)
        if "role" in candidate and candidate["role"] != key:
            warnings.append(
                f"skipping pullWorker {key!r}: manifest role {candidate['role']!r} does not match key"
            )
            continue
        candidate.setdefault("role", key)
        if candidate["role"] in BUILTIN_PULL_WORKERS:
            warnings.append(
                f"skipping pullWorker {candidate['role']!r}: cannot override built-in pull worker"
            )
            continue
        try:
            normalized = validate_worker_manifest(candidate)
        except ValueError as exc:
            warnings.append(f"skipping pullWorker {key!r}: {exc}")
            continue
        valid[normalized["role"]] = normalized

    return valid, warnings


def export_worker_protocol_spec() -> dict[str, Any]:
    """Return the complete machine-readable Team Up Open Worker Protocol v1.0 spec."""
    return {
        "protocolVersion": WORKER_PROTOCOL_VERSION,
        "builtinPullWorkers": list(BUILTIN_PULL_WORKERS),
        "reservedPushRoles": sorted(RESERVED_PUSH_ROLES),
        "transports": {
            "mcp_stdio": {
                "targetClass": "Desktop Agent",
                "referenceWorker": "kimiwork",
                "framing": ["ndjson", "content-length"],
                "authModel": "local_cli_session_proof",
                "entrypoint": "python -m teamupd.mcp_worker --role <role>",
            },
            "mcp_remote": {
                "targetClass": "Web Agent",
                "referenceWorker": "geminiweb",
                "framing": ["streamable_http_jsonrpc"],
                "authModel": "oauth2_pkce_bearer_and_immutable_role_binding",
                "entrypoint": "https://<tunnel-host>/mcp",
            },
        },
        "tools": {
            "core": [
                {
                    "name": "teamup_wait_for_card",
                    "description": "Poll or non-blocking check for queued cards assigned to the bound role and optionally auto-claim a lease.",
                },
                {
                    "name": "teamup_list_cards",
                    "description": "Read-only inspection of queued cards and active leases for the bound role.",
                },
                {
                    "name": "teamup_heartbeat",
                    "description": "Report progress and extend the active lease TTL before expiration.",
                },
                {
                    "name": "teamup_submit_card",
                    "description": "Submit completed work, triggering write-scope checks and pre-approved verifyCommands gates.",
                },
                {
                    "name": "teamup_release_card",
                    "description": "Actively release an active lease with a reason so the card can be rescheduled.",
                },
            ],
            "workspaceSandbox": [
                {
                    "name": "teamup_list_files",
                    "description": "List non-sensitive files inside the active lease worktree without following symlinks.",
                },
                {
                    "name": "teamup_read_file",
                    "description": "Read a bounded line range of a text file inside the active lease worktree.",
                },
                {
                    "name": "teamup_read_files_batch",
                    "description": "Read 1..16 text files in one call with a 128 KiB budget and per-item error isolation.",
                },
                {
                    "name": "teamup_edit_file",
                    "description": "Edit an approved-path file in replace or write mode with optional expected_hash and idempotent operation_id.",
                },
                {
                    "name": "teamup_run_verify",
                    "description": "Execute only the card's pre-approved verifyCommands inside the active worktree (no arbitrary shell).",
                },
            ],
            "all": list(CORE_PULL_TOOLS) + list(WORKSPACE_SANDBOX_TOOLS),
        },
        "leaseLifecycle": {
            "states": [
                "queued",
                "claimed",
                "running",
                "verifying",
                "submitted",
                "accepted",
                "released",
                "expired",
            ],
            "maxSubmitAttempts": 3,
            "retryInPlaceSupported": True,
            "failureCodes": [
                "workbench_unavailable",
                "unauthorized",
                "sensitive_path_denied",
                "symlink_path_denied",
                "binary_file_denied",
                "ambiguous_redaction_denied",
                "headless_write_scope_mismatch",
                "verify_hook_failed",
                "remote_verify_failed",
            ],
        },
        "securityRedlines": [
            "Worker role is bound immutably by the transport/gateway and cannot be overridden via tool arguments.",
            "All workspace file access is jailed to the active lease worktreePath and card.paths allowlist.",
            "UNC paths, symlinks, NTFS reparse points, sensitive credential files, and binary files are denied fail-closed.",
            "Secret redaction runs before remote reads; ambiguous redaction boundaries fail closed.",
            "Arbitrary shell execution is forbidden; workers may only run card-declared verifyCommands.",
            "Remote pull workers execute verification inside isolated Docker verification sandboxes when configured.",
        ],
        "declarativeConfig": {
            "path": "~/.teamup/hosts.json",
            "key": "pullWorkers",
            "maxBytes": _MAX_CONFIG_BYTES,
            "maxConcurrencyRange": [1, 4],
            "maxDisplayNameChars": _MAX_DISPLAY_NAME_CHARS,
            "allowedHomepageSchemes": ["https"],
        },
    }
