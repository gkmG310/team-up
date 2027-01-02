"""Gemini Web 2-minute remote MCP setup wizard (`python -m teamupd.remote_mcp_setup`).

Pure-stdlib, read-only, fail-safe diagnostics for exposing the Team Up remote
Streamable HTTP MCP gateway (`teamupd.mcp_remote`) through Tailscale Funnel:

1. Tailscale status (`tailscale status --json`) and Funnel root mapping
   (`tailscale funnel status`).
2. `remote-mcp-auth.json` (or legacy `remote-mcp-config.json`) presence check
   with strictly redacted output (`configExists`, `hasCredentials`, `publicUrl`);
   secrets/tokens/hashes never leave this module.
3. Docker executable + verification image readiness (`python:3.12-slim` or
   `TEAMUP_DOCKER_VERIFY_IMAGE`).
4. Loopback gateway OAuth discovery probe
   (`GET http://127.0.0.1:<port>/.well-known/oauth-protected-resource`, 2s).

Every live probe is read-only, bounded to <= 5s per subprocess, uses
`windows_no_window_kwargs()` on Windows, and accepts injected callables for
fully offline tests.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any
import urllib.request
from urllib.parse import urlsplit, urlunsplit

from . import _resolve_default_data_root
from .docker_verify import (
    REMOTE_VERIFY_MODE_AUTO,
    REMOTE_VERIFY_MODE_DOCKER,
    REMOTE_VERIFY_MODE_HOST,
    configured_docker_verify_image,
    configured_remote_verify_mode,
)
from .env_sync import windows_no_window_kwargs

__all__ = [
    "DEFAULT_PORT",
    "DEFAULT_VERIFY_IMAGE",
    "CONFIG_FILENAME",
    "TAILSCALE_INSTALL_URL",
    "DOCKER_INSTALL_URL",
    "run_setup_wizard",
    "main",
]

DEFAULT_PORT = 8767
DEFAULT_VERIFY_IMAGE = "python:3.12-slim"
DEFAULT_GIT_VERIFY_IMAGE = "teamup-python-git:3.12-slim"
GIT_IMAGE_BUILD_COMMAND = "python -B -m teamupd.docker_verify build-git-image"
CONFIG_FILENAME = "remote-mcp-config.json"
AUTH_STORE_FILENAME = "remote-mcp-auth.json"
TAILSCALE_INSTALL_URL = "https://tailscale.com/download"
DOCKER_INSTALL_URL = "https://docs.docker.com/get-docker/"
PROBE_TIMEOUT_SEC = 5.0
GATEWAY_TIMEOUT_SEC = 2.0
MAX_CONFIG_BYTES = 2 * 1024 * 1024

_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:@-]{0,200}$")
_SHELL_META_RE = re.compile(r'[$`;|&()<>\'"\\%@]')
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_HOST_CHARS_RE = re.compile(r"^[a-z0-9.-]+$")
_CONFIG_ALLOWED_KEYS = frozenset(("ok", "configExists", "hasCredentials", "publicUrl"))


def _platform_key() -> str:
    if sys.platform.startswith("win") or os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _tailscale_install_command() -> str:
    platform = _platform_key()
    if platform == "windows":
        return "winget install --id Tailscale.Tailscale -e"
    if platform == "macos":
        return "brew install --cask tailscale"
    return "curl -fsSL https://tailscale.com/install.sh | sh"


def _docker_install_command() -> str:
    platform = _platform_key()
    if platform == "windows":
        return "winget install -e --id Docker.DockerDesktop"
    if platform == "macos":
        return "brew install --cask docker"
    return "sudo apt-get install -y docker.io"


def _configured_verify_image() -> str:
    return configured_docker_verify_image()


def _find_executable(name: str, windows_candidates: tuple[str, ...] = ()) -> str:
    try:
        found = shutil.which(name)
    except (OSError, ValueError):
        found = None
    if found:
        return str(found)
    if os.name == "nt":
        for candidate in windows_candidates:
            try:
                if Path(candidate).is_file():
                    return candidate
            except OSError:
                continue
    return ""


def _run_command(command: list[str], timeout: float = PROBE_TIMEOUT_SEC) -> subprocess.CompletedProcess[str] | None:
    """Run a read-only probe command with bounded timeout and no console window on Windows."""
    try:
        return subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=min(float(timeout), PROBE_TIMEOUT_SEC),
            check=False,
            **windows_no_window_kwargs(),
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _funnel_text_targets_loopback(text: str, port: int) -> bool:
    """Return True when a `(Funnel on)` block maps `/` to loopback:<port>."""
    try:
        target_port = int(port)
    except (TypeError, ValueError):
        return False
    port_re = re.compile(rf"(?:127\.0\.0\.1|localhost|\[::1\]):{target_port}(?=\s|$)")
    funnel_on = False
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        lowered = line.lower()
        if "(funnel on)" in lowered:
            funnel_on = True
        elif (
            "(tailnet only)" in lowered
            or "(funnel off)" in lowered
            or ("://" in lowered and not line.startswith("|"))
        ):
            funnel_on = False
        if not funnel_on:
            continue
        if not re.search(r"(?:^|[\s|])/(?:\s|$)", line):
            continue
        if port_re.search(line):
            return True
    return False


def _default_probe_tailscale(port: int) -> dict[str, Any]:
    exe = _find_executable("tailscale", (r"C:\Program Files\Tailscale\tailscale.exe",))
    if not exe:
        return {
            "installed": False,
            "loggedIn": False,
            "dnsName": "",
            "baseUrl": "",
            "funnelActive": False,
            "reason": "not_installed",
        }
    status_proc = _run_command([exe, "status", "--json"], PROBE_TIMEOUT_SEC)
    if status_proc is None or status_proc.returncode != 0:
        return {
            "installed": True,
            "loggedIn": False,
            "dnsName": "",
            "baseUrl": "",
            "funnelActive": False,
            "reason": "not_logged_in",
        }
    try:
        status_data = json.loads(status_proc.stdout or "{}")
    except (TypeError, ValueError):
        status_data = {}
    if not isinstance(status_data, dict):
        status_data = {}
    self_obj = status_data.get("Self")
    raw_dns = self_obj.get("DNSName") if isinstance(self_obj, dict) else ""
    dns = _clean_dns_name(raw_dns)
    backend = str(status_data.get("BackendState") or "").strip()
    logged_in = bool(dns) and backend not in ("NeedsLogin", "NeedsMachineAuth", "Stopped", "NoState")
    if not logged_in:
        return {
            "installed": True,
            "loggedIn": False,
            "dnsName": "",
            "baseUrl": "",
            "funnelActive": False,
            "reason": "not_logged_in",
        }
    funnel_proc = _run_command([exe, "funnel", "status"], PROBE_TIMEOUT_SEC)
    funnel_text = ""
    if funnel_proc is not None and funnel_proc.returncode == 0:
        funnel_text = funnel_proc.stdout or ""
    funnel_active = _funnel_text_targets_loopback(funnel_text, port)
    return {
        "installed": True,
        "loggedIn": True,
        "dnsName": dns,
        "baseUrl": f"https://{dns}",
        "funnelActive": funnel_active,
        "reason": "ready" if funnel_active else "funnel_missing",
    }


def _configured_git_verify_image() -> str:
    raw = str(os.environ.get("TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE") or "").strip()
    if raw and ".." not in raw and _IMAGE_RE.fullmatch(raw):
        return raw
    return DEFAULT_GIT_VERIFY_IMAGE


def _default_probe_docker() -> dict[str, Any]:
    git_image = _configured_git_verify_image()
    try:
        image = _configured_verify_image()
    except ValueError:
        return {
            "installed": False,
            "daemonReady": False,
            "osType": "",
            "image": "",
            "imageReady": False,
            "gitImage": git_image,
            "gitImageReady": None,
            "reason": "invalid_image",
        }
    exe = _find_executable(
        "docker",
        (r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",),
    )
    if not exe:
        return {
            "installed": False,
            "daemonReady": False,
            "osType": "",
            "image": image,
            "imageReady": False,
            "gitImage": git_image,
            "gitImageReady": False,
            "reason": "not_installed",
        }
    info_proc = _run_command([exe, "info", "--format", "{{.ServerVersion}}|{{.OSType}}"], PROBE_TIMEOUT_SEC)
    info_raw = (info_proc.stdout or "").strip() if info_proc is not None else ""
    if info_proc is None or info_proc.returncode != 0 or not info_raw:
        return {
            "installed": True,
            "daemonReady": False,
            "osType": "",
            "image": image,
            "imageReady": False,
            "gitImage": git_image,
            "gitImageReady": False,
            "reason": "daemon_unavailable",
        }
    ver_part, sep, os_part = info_raw.partition("|")
    if not ver_part.strip():
        return {
            "installed": True,
            "daemonReady": False,
            "osType": "",
            "image": image,
            "imageReady": False,
            "gitImage": git_image,
            "gitImageReady": False,
            "reason": "daemon_unavailable",
        }
    os_type = os_part.strip().lower() if sep else ""
    if os_type != "linux":
        return {
            "installed": True,
            "daemonReady": True,
            "linuxEngine": False,
            "osType": os_type,
            "image": image,
            "imageReady": False,
            "gitImage": git_image,
            "gitImageReady": None,
            "reason": "docker_linux_engine_required",
        }
    inspect_proc = _run_command(
        [exe, "image", "inspect", image, "--format", "{{.Id}}"],
        PROBE_TIMEOUT_SEC,
    )
    image_ready = bool(
        inspect_proc is not None
        and inspect_proc.returncode == 0
        and (inspect_proc.stdout or "").strip()
    )
    git_inspect_proc = _run_command(
        [exe, "image", "inspect", git_image, "--format", "{{.Id}}"],
        PROBE_TIMEOUT_SEC,
    )
    git_image_ready = bool(
        git_inspect_proc is not None
        and git_inspect_proc.returncode == 0
        and (git_inspect_proc.stdout or "").strip()
    )
    return {
        "installed": True,
        "daemonReady": True,
        "linuxEngine": True,
        "osType": os_type,
        "image": image,
        "imageReady": image_ready,
        "gitImage": git_image,
        "gitImageReady": git_image_ready,
        "reason": "ready" if image_ready else "image_missing",
    }


def _default_probe_gateway(port: int) -> dict[str, Any]:
    port_int = int(port)
    url = f"http://127.0.0.1:{port_int}/.well-known/oauth-protected-resource"
    try:
        request = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Accept": "application/json",
                "User-Agent": "teamup-remote-mcp-setup/1",
            },
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=GATEWAY_TIMEOUT_SEC) as resp:
            status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
            body = resp.read(65536)
        ok = status == 200
        if ok:
            try:
                payload = json.loads(body.decode("utf-8", errors="replace"))
            except (TypeError, ValueError):
                payload = None
            ok = isinstance(payload, dict) and bool(
                payload.get("resource")
                or payload.get("authorization_servers")
                or payload.get("scopes_supported")
            )
        return {
            "ok": ok,
            "listening": ok,
            "status": status,
            "url": url,
            "reason": "ready" if ok else "unexpected_response",
        }
    except Exception:  # noqa: BLE001 - probes must be fail-safe
        return {
            "ok": False,
            "listening": False,
            "status": 0,
            "url": url,
            "reason": "not_listening",
        }


def _is_valid_hostname(host: str) -> bool:
    if not host or len(host) > 253 or not _HOST_CHARS_RE.fullmatch(host):
        return False
    labels = host.split(".")
    if any(not label for label in labels):
        return False
    return all(_HOST_LABEL_RE.fullmatch(label) for label in labels)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _normalize_public_url(raw: Any) -> str:
    raw_text = str(raw or "")
    if not raw_text or len(raw_text) > 2048 or _has_control_chars(raw_text):
        return ""
    text = raw_text.strip()
    if _SHELL_META_RE.search(text) or any(ch.isspace() for ch in text):
        return ""
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme.lower() != "https":
        return ""
    if parsed.fragment or parsed.query or parsed.username or parsed.password:
        return ""
    if parsed.path not in ("", "/"):
        return ""
    host = (parsed.hostname or "").rstrip(".").lower()
    if not _is_valid_hostname(host):
        return ""
    netloc = host if port is None or port == 443 else f"{host}:{port}"
    return urlunsplit(("https", netloc, "", "", ""))


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > MAX_CONFIG_BYTES:
            return None
        raw = path.read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _is_credential_key(key: Any) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", str(key or "").lower())
    if not normalized:
        return False
    for needle in (
        "secret",
        "token",
        "hash",
        "password",
        "passwd",
        "clientid",
        "apikey",
        "privatekey",
        "credential",
    ):
        if needle in normalized:
            return True
    return normalized in ("pin", "adminpin", "auth") or normalized.endswith("pin") or normalized.endswith("auth")


def _mapping_has_credentials(value: Any, depth: int = 0) -> bool:
    """Detect credential material by key name only; values are never returned."""
    if depth > 6:
        return False
    if isinstance(value, Mapping):
        for key, item in value.items():
            if _is_credential_key(key) and _nonempty_secret_like(item):
                return True
            if isinstance(item, (Mapping, list, tuple)) and _mapping_has_credentials(item, depth + 1):
                return True
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (Mapping, list, tuple)) and _mapping_has_credentials(item, depth + 1):
                return True
    return False


def _nonempty_secret_like(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (Mapping, list, tuple)):
        return bool(value)
    return True


def _auth_store_initialized(data_dir: Path) -> bool:
    data = _read_json_dict(data_dir / AUTH_STORE_FILENAME)
    if not isinstance(data, dict):
        return False
    static_client = data.get("staticClient")
    if not isinstance(static_client, dict):
        return False
    has_client = bool(
        str(static_client.get("clientId") or "").strip()
        and _nonempty_secret_like(static_client.get("secretHash"))
        and not (static_client.get("redirectUris") is None)
    )
    has_pin = _nonempty_secret_like(data.get("pinHash"))
    return bool(has_client and has_pin)


def _check_config(data_dir: Path, fallback_public_url: str = "") -> dict[str, Any]:
    config_path = data_dir / CONFIG_FILENAME
    auth_path = data_dir / AUTH_STORE_FILENAME
    try:
        config_exists = bool(config_path.is_file())
    except OSError:
        config_exists = False
    try:
        auth_exists = bool(auth_path.is_file())
    except OSError:
        auth_exists = False
    public_url = ""
    has_credentials = False
    config_data = _read_json_dict(config_path) if config_exists else None
    if isinstance(config_data, dict):
        has_credentials = _mapping_has_credentials(config_data)
        public_url = _normalize_public_url(config_data.get("publicUrl"))
    auth_data = _read_json_dict(auth_path) if auth_exists else None
    if isinstance(auth_data, dict):
        if not public_url:
            public_url = _normalize_public_url(auth_data.get("publicUrl"))
        if not has_credentials:
            has_credentials = _auth_store_initialized(data_dir) or _mapping_has_credentials(auth_data)
    if not has_credentials and not auth_exists:
        has_credentials = _auth_store_initialized(data_dir)
    any_exists = bool(config_exists or auth_exists)
    fallback_url = _normalize_public_url(fallback_public_url) if auth_exists else ""
    effective_url = public_url or fallback_url
    ok = bool(any_exists and has_credentials and effective_url)
    return {
        "ok": ok,
        "configExists": any_exists,
        "hasCredentials": bool(has_credentials),
        "publicUrl": public_url,
    }


def _first_present(mapping: Mapping[str, Any], names: tuple[str, ...]) -> tuple[bool, Any]:
    for name in names:
        if name in mapping:
            return True, mapping[name]
    lowered = {str(k).lower(): k for k in mapping.keys()}
    for name in names:
        actual = lowered.get(name.lower())
        if actual is not None and actual in mapping:
            return True, mapping[actual]
    return False, None


def _first_bool(mapping: Mapping[str, Any], names: tuple[str, ...]) -> bool | None:
    found, value = _first_present(mapping, names)
    if not found:
        return None
    return bool(value)


def _call_probe(probe: Callable[..., Any], port: int) -> Any:
    try:
        signature = inspect.signature(probe)
    except (TypeError, ValueError):
        signature = None
    if signature is not None:
        positional = 0
        has_varargs = False
        has_varkw = False
        has_port_kw = False
        for param in signature.parameters.values():
            if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
                positional += 1
                if param.name == "port":
                    has_port_kw = True
            elif param.kind == inspect.Parameter.VAR_POSITIONAL:
                has_varargs = True
            elif param.kind == inspect.Parameter.VAR_KEYWORD:
                has_varkw = True
        if has_varargs or positional >= 1:
            return probe(port)
        if has_port_kw or has_varkw:
            return probe(port=port)
        return probe()
    return probe(port)


def _clean_dns_name(raw: Any) -> str:
    raw_text = str(raw or "")
    if not raw_text or len(raw_text) > 512 or _has_control_chars(raw_text):
        return ""
    text = raw_text.strip().lower()
    if _SHELL_META_RE.search(text) or any(ch.isspace() for ch in text):
        return ""
    if text.startswith("https://"):
        text = text[8:]
    elif text.startswith("http://"):
        text = text[7:]
    text = text.rstrip(".")
    if not _is_valid_hostname(text):
        return ""
    return text


def _normalize_tailscale_probe(raw: Any, port: int) -> dict[str, Any]:
    installed = False
    logged_in = False
    dns_name = ""
    base_url = ""
    funnel_active = False
    if isinstance(raw, bool):
        installed = raw
        logged_in = raw
        funnel_active = raw
    elif isinstance(raw, Mapping):
        nested_ts = raw.get("tailscale") if isinstance(raw.get("tailscale"), Mapping) else None
        ts_source: Mapping[str, Any] = nested_ts if isinstance(nested_ts, Mapping) else raw
        ok_flat = _first_bool(ts_source, ("ok", "ready"))
        explicit_installed = _first_bool(
            ts_source,
            ("installed", "isInstalled", "available", "found", "exists", "cliAvailable"),
        )
        explicit_logged = _first_bool(
            ts_source,
            ("loggedIn", "logged_in", "authenticated", "connected"),
        )
        found_dns, dns_val = _first_present(
            ts_source,
            ("dnsName", "dns_name", "DNSName", "selfDnsName", "hostname", "host"),
        )
        if not found_dns:
            self_obj = raw.get("Self") if isinstance(raw.get("Self"), Mapping) else None
            if isinstance(self_obj, Mapping):
                dns_val = self_obj.get("DNSName")
                found_dns = dns_val is not None
        if found_dns:
            dns_name = _clean_dns_name(dns_val)
        found_base, base_val = _first_present(ts_source, ("baseUrl", "base_url", "tailscaleUrl", "url"))
        if found_base:
            base_url = _normalize_public_url(base_val)
        if not base_url and dns_name:
            base_url = _normalize_public_url(f"https://{dns_name}")
        backend_state = str(
            _first_present(ts_source, ("backendState", "BackendState"))[1] or ""
        ).strip()
        if explicit_installed is None:
            installed = bool(ok_flat is True or dns_name or base_url or explicit_logged is not None)
        else:
            installed = explicit_installed
        if explicit_logged is None:
            if backend_state in ("NeedsLogin", "NeedsMachineAuth", "Stopped", "NoState"):
                logged_in = False
            else:
                logged_in = bool(dns_name or base_url) and installed
        else:
            logged_in = explicit_logged and installed

        nested_funnel = raw.get("funnel") if isinstance(raw.get("funnel"), Mapping) else None
        funnel_raw: Any = None
        has_funnel_key = False
        if isinstance(nested_funnel, Mapping):
            has_funnel_key = True
            funnel_checked = False
            for name in ("ok", "active", "configured", "enabled", "funnelActive", "listening", "ready"):
                if name in nested_funnel:
                    funnel_raw = bool(nested_funnel[name])
                    funnel_checked = True
                    break
            if not funnel_checked:
                target_text = " ".join(
                    str(v)
                    for k, v in nested_funnel.items()
                    if k in ("target", "proxy", "url", "port", "root", "status")
                )
                funnel_raw = _funnel_text_targets_loopback(target_text, int(port))
        else:
            for name in (
                "funnelActive",
                "funnel_active",
                "funnelOn",
                "funnelConfigured",
                "funnelEnabled",
                "funnelOk",
                "funnelReady",
                "funnel",
            ):
                found, value = _first_present(raw, (name,))
                if found:
                    has_funnel_key = True
                    if isinstance(value, Mapping):
                        funnel_raw = bool(
                            _first_bool(value, ("ok", "active", "configured", "enabled", "ready"))
                        )
                        if not funnel_raw:
                            target_text = " ".join(str(v) for v in value.values())
                            funnel_raw = _funnel_text_targets_loopback(target_text, int(port))
                    elif isinstance(value, str):
                        funnel_raw = _funnel_text_targets_loopback(value, int(port))
                    else:
                        funnel_raw = bool(value)
                    break
            if not has_funnel_key:
                found_target, target_val = _first_present(
                    raw,
                    ("funnelTarget", "funnel_target", "funnelStatus", "funnel_status"),
                )
                if found_target:
                    has_funnel_key = True
                    text = str(target_val or "")
                    funnel_raw = _funnel_text_targets_loopback(text, int(port))
        funnel_active = bool(funnel_raw)
    tailscale_ok = bool(installed and logged_in and (base_url or dns_name))
    funnel_ok = bool(tailscale_ok and funnel_active)
    if base_url and not dns_name:
        dns_name = _clean_dns_name(base_url)
    if not installed:
        tailscale_reason = "not_installed"
    elif not logged_in:
        tailscale_reason = "not_logged_in"
    elif not tailscale_ok:
        tailscale_reason = "no_dns_name"
    else:
        tailscale_reason = "ready"
    if funnel_ok:
        funnel_reason = "ready"
    elif not tailscale_ok:
        funnel_reason = "tailscale_unavailable"
    else:
        funnel_reason = "not_configured"
    target = f"http://127.0.0.1:{int(port)}"
    return {
        "tailscale": {
            "ok": tailscale_ok,
            "installed": bool(installed),
            "loggedIn": bool(logged_in and installed),
            "dnsName": dns_name,
            "baseUrl": base_url,
            "installUrl": TAILSCALE_INSTALL_URL,
            "installCommand": _tailscale_install_command(),
            "loginCommand": "tailscale up",
            "reason": tailscale_reason,
        },
        "funnel": {
            "ok": funnel_ok,
            "active": bool(funnel_active and tailscale_ok),
            "target": target,
            "command": f"tailscale funnel --bg {target}",
            "reason": funnel_reason,
        },
    }


def _normalize_docker_probe(
    raw: Any,
    *,
    remote_verify_mode: str = REMOTE_VERIFY_MODE_AUTO,
) -> dict[str, Any]:
    git_image = _configured_git_verify_image()
    docker_required = remote_verify_mode == REMOTE_VERIFY_MODE_DOCKER
    try:
        image = _configured_verify_image()
        image_invalid = False
    except ValueError:
        image = ""
        image_invalid = True

    if remote_verify_mode == REMOTE_VERIFY_MODE_HOST:
        return {
            "ok": False,
            "optional": True,
            "required": False,
            "remoteVerifyMode": REMOTE_VERIFY_MODE_HOST,
            "effectiveVerifyMode": REMOTE_VERIFY_MODE_HOST,
            "installed": False,
            "daemonReady": False,
            "osType": "",
            "image": image,
            "imageReady": False,
            "gitImage": git_image,
            "gitImageReady": None,
            "installUrl": DOCKER_INSTALL_URL,
            "installCommand": _docker_install_command(),
            "pullCommand": f"docker pull {image}" if image else "",
            "gitBuildCommand": GIT_IMAGE_BUILD_COMMAND,
            "reason": "skipped_host_mode",
        }
    installed = False
    daemon_ready = False
    image_ready = False
    git_image_ready: bool | None = None
    os_type = ""
    linux_engine_ok = True
    if isinstance(raw, bool):
        installed = raw
        daemon_ready = raw
        image_ready = raw
    elif isinstance(raw, Mapping):
        ok_raw = _first_bool(raw, ("ok", "ready"))
        explicit_installed = _first_bool(
            raw,
            ("installed", "dockerInstalled", "available", "found", "cliAvailable", "exe"),
        )
        explicit_daemon = _first_bool(
            raw,
            ("daemonReady", "daemonRunning", "engineReady", "engineRunning", "running", "connected"),
        )
        explicit_image = _first_bool(
            raw,
            ("imageReady", "imageAvailable", "imagePresent", "imageExists", "imagePulled", "hasImage"),
        )
        explicit_git_image = _first_bool(
            raw,
            ("gitImageReady", "hasGitImage", "git_image_ready"),
        )
        explicit_linux_engine = _first_bool(
            raw,
            ("linuxEngine", "linux_engine"),
        )
        found_os_type, os_type_val = _first_present(raw, ("osType", "os_type", "OSType"))
        if found_os_type:
            os_type = str(os_type_val or "").strip().lower()
        raw_reason = str(_first_present(raw, ("reason",))[1] or "").strip().lower()
        if raw_reason in ("invalid_image", "invalid_image_config"):
            image_invalid = True
        if explicit_linux_engine is False or raw_reason in ("docker_linux_engine_required", "linux_engine_required"):
            linux_engine_ok = False
        elif os_type and os_type != "linux":
            linux_engine_ok = False
        found_image, image_val = _first_present(raw, ("image", "imageName", "verifyImage"))
        if found_image and not image_invalid:
            candidate = str(image_val or "").strip()
            if candidate:
                if ".." not in candidate and _IMAGE_RE.fullmatch(candidate):
                    image = candidate
                else:
                    image = ""
                    image_invalid = True
        found_git_image, git_image_val = _first_present(raw, ("gitImage", "git_image"))
        if found_git_image:
            candidate_git = str(git_image_val or "").strip()
            if candidate_git and ".." not in candidate_git and _IMAGE_RE.fullmatch(candidate_git):
                git_image = candidate_git
        if explicit_installed is None:
            installed = bool(
                ok_raw is True
                or explicit_daemon is True
                or explicit_image is True
            )
        else:
            installed = explicit_installed
        if explicit_daemon is None:
            daemon_ready = bool(installed and (ok_raw is True or explicit_image is not None))
        else:
            daemon_ready = bool(explicit_daemon and installed)
        if explicit_image is None:
            image_ready = bool(installed and ok_raw is True)
        else:
            image_ready = bool(explicit_image and installed)
        if explicit_git_image is not None:
            git_image_ready = bool(explicit_git_image and installed and daemon_ready and linux_engine_ok)

    if image_invalid:
        image = ""
        image_ready = False
        git_image_ready = None
    elif not linux_engine_ok:
        image_ready = False
        git_image_ready = None

    docker_ok = bool(installed and daemon_ready and linux_engine_ok and image_ready and not image_invalid)
    if docker_ok:
        reason = "ready"
        effective_mode = REMOTE_VERIFY_MODE_DOCKER
    elif image_invalid:
        reason = "invalid_image"
        effective_mode = "docker_unavailable"
    else:
        if not installed:
            reason = "not_installed"
        elif not daemon_ready:
            reason = "daemon_unavailable"
        elif not linux_engine_ok:
            reason = "docker_linux_engine_required"
        else:
            reason = "image_missing"
        effective_mode = "docker_unavailable" if docker_required else "host_fallback"
    return {
        "ok": docker_ok,
        "optional": not docker_required,
        "required": docker_required,
        "remoteVerifyMode": remote_verify_mode,
        "effectiveVerifyMode": effective_mode,
        "installed": bool(installed),
        "daemonReady": bool(daemon_ready),
        "osType": os_type,
        "image": image,
        "imageReady": bool(image_ready),
        "gitImage": git_image,
        "gitImageReady": git_image_ready,
        "installUrl": DOCKER_INSTALL_URL,
        "installCommand": _docker_install_command(),
        "pullCommand": f"docker pull {image}" if image else "",
        "gitBuildCommand": GIT_IMAGE_BUILD_COMMAND,
        "reason": reason,
    }


def _normalize_gateway_probe(raw: Any, port: int) -> dict[str, Any]:
    url = f"http://127.0.0.1:{int(port)}/.well-known/oauth-protected-resource"
    status_code = 0
    ok = False
    if isinstance(raw, bool):
        ok = raw
    elif isinstance(raw, int):
        status_code = raw
        ok = raw == 200
    elif isinstance(raw, Mapping):
        explicit_ok = _first_bool(
            raw,
            ("ok", "listening", "reachable", "up", "healthy", "ready"),
        )
        found_status, status_val = _first_present(raw, ("status", "statusCode", "status_code"))
        if found_status:
            try:
                status_code = int(status_val)
            except (TypeError, ValueError):
                status_code = 0
        if explicit_ok is None:
            ok = bool(status_code == 200)
        else:
            ok = explicit_ok
    return {
        "ok": bool(ok),
        "listening": bool(ok),
        "url": url,
        "statusCode": status_code if status_code else (200 if ok else 0),
        "reason": "ready" if ok else "not_listening",
    }


def _quote_shell_arg(value: Any) -> str:
    text = "".join(
        ch for ch in str(value) if not _has_control_chars(ch)
    ).replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{text}"'


def _quote_data_root(data_dir: Path | None) -> str:
    if data_dir is None:
        return ""
    return f" --data-root {_quote_shell_arg(str(data_dir))}"


def _build_gemini_guide(mcp_url: str) -> dict[str, list[str]]:
    display_url = mcp_url or "https://<your-funnel-host>/mcp"
    return {
        "en": [
            "1. Open https://gemini.google.com/customize/connectors and click '+ Custom' (自定义).",
            f"2. Paste the MCP server URL {display_url}; under 'Advanced settings', paste the Client ID and Client Secret printed by `python -B -m teamupd.mcp_remote init`.",
            "3. Click Next, enter the Admin PIN printed by init on the authorization page to finish one-time binding, then set all 10 Teamup Remote MCP tools to 'Always allow'.",
        ],
        "zh": [
            "1. 打开 https://gemini.google.com/customize/connectors，点击右上角「+ 自定义」。",
            f"2. 在 MCP 服务器网址粘贴 {display_url}；展开「其他设置」，填入 `python -B -m teamupd.mcp_remote init` 输出的客户端 ID 与客户端密钥。",
            "3. 点击「下一个」，在授权页面输入 init 输出的 adminPin 完成一次性绑定，并把 10 个 Teamup Remote MCP 工具全部设为「始终允许」。",
        ],
    }


def _build_next_commands(
    checks: Mapping[str, Mapping[str, Any]],
    *,
    port: int,
    data_dir: Path | None,
    public_base: str,
) -> list[str]:
    commands: list[str] = []

    def add(command: str) -> None:
        if command and command not in commands:
            commands.append(command)

    tailscale = checks["tailscale"]
    funnel = checks["funnel"]
    config = checks["config"]
    docker = checks["docker"]
    gateway = checks["gateway"]

    if not tailscale["ok"]:
        if not tailscale["installed"]:
            add(str(tailscale["installCommand"]))
        if not tailscale["loggedIn"]:
            add(str(tailscale["loginCommand"]))
    if not funnel["ok"]:
        add(str(funnel["command"]))

    data_flag = _quote_data_root(data_dir)
    if not config["ok"]:
        add(f"python -B -m teamupd.mcp_remote init --port {int(port)}{data_flag}")
    docker_required = bool(docker.get("required", False))
    docker_reason = str(docker.get("reason") or "")
    if docker_required and not docker["ok"]:
        if docker_reason not in ("invalid_image", "docker_linux_engine_required"):
            if not docker["installed"]:
                add(str(docker["installCommand"]))
            add(str(docker["pullCommand"]))
    if (
        (docker_required or docker["ok"])
        and docker_reason not in ("invalid_image", "docker_linux_engine_required")
        and docker.get("gitImageReady") is False
    ):
        add(str(docker.get("gitBuildCommand") or GIT_IMAGE_BUILD_COMMAND))
    if not gateway["ok"]:
        serve_public = public_base or "https://<your-funnel-host>"
        add(
            f"python -B -m teamupd.mcp_remote serve --port {int(port)} "
            f"--public-url {serve_public}{data_flag}"
        )
    return commands


def run_setup_wizard(
    *,
    port: int = DEFAULT_PORT,
    public_url: str = "",
    data_dir: Path | None = None,
    dry_run: bool = False,
    probe_tailscale: Callable[..., Any] | None = None,
    probe_docker: Callable[..., Any] | None = None,
    probe_gateway: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the read-only Gemini Web remote MCP setup wizard.

    Injected probes:
    - `probe_tailscale(port)` may be zero-arg or one-arg and returns a mapping
      with `installed`, `loggedIn`, `dnsName`, `funnelActive` (or nested
      `tailscale` / `funnel` mappings).
    - `probe_docker()` returns a mapping with `installed`, `daemonReady`,
      `imageReady`, optional `image` and `ok`.
    - `probe_gateway(port)` returns a bool, HTTP status int, or mapping with
      `ok` / `listening` / `status`.
    """
    try:
        port_int = int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError("port must be an integer between 1 and 65535") from exc
    if not (1 <= port_int <= 65535):
        raise ValueError("port must be an integer between 1 and 65535")

    raw_public = str(public_url or "")
    explicit_public = _normalize_public_url(raw_public) if raw_public else ""
    if raw_public and not explicit_public:
        raise ValueError("public_url must be a valid https:// base URL")
    resolved_data_dir = Path(data_dir).expanduser() if data_dir is not None else _resolve_default_data_root()

    if probe_tailscale is None:
        raw_tailscale = _default_probe_tailscale(port_int)
    else:
        try:
            raw_tailscale = _call_probe(probe_tailscale, port_int)
        except Exception:  # noqa: BLE001 - probes must be fail-safe
            raw_tailscale = {"installed": False, "loggedIn": False, "funnelActive": False}

    remote_verify_mode = configured_remote_verify_mode()
    docker_required = remote_verify_mode == REMOTE_VERIFY_MODE_DOCKER

    if remote_verify_mode == REMOTE_VERIFY_MODE_HOST:
        raw_docker: Any = {"installed": False, "daemonReady": False, "imageReady": False}
    elif probe_docker is None:
        raw_docker = _default_probe_docker()
    else:
        try:
            raw_docker = _call_probe(probe_docker, port_int)
        except Exception:  # noqa: BLE001 - probes must be fail-safe
            raw_docker = {"installed": False}

    if probe_gateway is None:
        raw_gateway = _default_probe_gateway(port_int)
    else:
        try:
            raw_gateway = _call_probe(probe_gateway, port_int)
        except Exception:  # noqa: BLE001 - probes must be fail-safe
            raw_gateway = {"ok": False}

    normalized_ts = _normalize_tailscale_probe(raw_tailscale, port_int)
    fallback_public = explicit_public or str(normalized_ts["tailscale"].get("baseUrl") or "")
    try:
        config_check = _check_config(resolved_data_dir, fallback_public_url=fallback_public)
    except Exception:  # noqa: BLE001 - probes must be fail-safe
        config_check = {
            "ok": False,
            "configExists": False,
            "hasCredentials": False,
            "publicUrl": "",
        }

    checks: dict[str, Any] = {
        "tailscale": normalized_ts["tailscale"],
        "funnel": normalized_ts["funnel"],
        "config": {key: config_check[key] for key in ("ok", "configExists", "hasCredentials", "publicUrl")},
        "docker": _normalize_docker_probe(raw_docker, remote_verify_mode=remote_verify_mode),
        "gateway": _normalize_gateway_probe(raw_gateway, port_int),
    }

    base_public = (
        explicit_public
        or str(checks["tailscale"].get("baseUrl") or "")
        or str(checks["config"].get("publicUrl") or "")
    )
    base_public = _normalize_public_url(base_public) if base_public else ""
    mcp_url = f"{base_public}/mcp" if base_public else ""
    oauth_discovery_url = (
        f"{base_public}/.well-known/oauth-protected-resource" if base_public else ""
    )

    next_commands = _build_next_commands(
        checks,
        port=port_int,
        data_dir=data_dir,
        public_base=base_public,
    )
    docker_blocking = docker_required or checks["docker"].get("reason") == "invalid_image"
    ready = bool(
        checks["tailscale"]["ok"]
        and checks["funnel"]["ok"]
        and checks["config"]["ok"]
        and (checks["docker"]["ok"] or not docker_blocking)
        and checks["gateway"]["ok"]
        and mcp_url
    )
    return {
        "ok": ready,
        "ready": ready,
        "dryRun": bool(dry_run),
        "port": port_int,
        "remoteVerifyMode": remote_verify_mode,
        "publicUrl": base_public,
        "mcpUrl": mcp_url,
        "oauthDiscoveryUrl": oauth_discovery_url,
        "checks": checks,
        "nextCommands": next_commands,
        "geminiConnectGuide": _build_gemini_guide(mcp_url),
    }


def _mark(ok: bool, *, optional: bool = False) -> str:
    if ok:
        return "[ OK ]"
    return "[OPT ]" if optional else "[MISS]"


def _explain_tailscale(check: Mapping[str, Any], lang: str) -> str:
    if check.get("ok"):
        return f"logged in · {check.get('dnsName') or check.get('baseUrl')}"
    reason = str(check.get("reason") or "")
    if reason == "not_installed":
        if lang == "zh":
            return (
                f"未安装 · 从 {TAILSCALE_INSTALL_URL} 安装"
                f"（如 {check.get('installCommand')}）"
            )
        return (
            f"not installed · install from {TAILSCALE_INSTALL_URL} "
            f"(e.g. {check.get('installCommand')})"
        )
    if reason == "not_logged_in":
        if lang == "zh":
            return "已安装但未登录 · 执行 `tailscale up` 并完成浏览器登录"
        return "installed but not logged in · run `tailscale up` and sign in"
    if lang == "zh":
        return "未获取到 Tailscale DNSName"
    return "Tailscale DNSName unavailable"


def _explain_funnel(check: Mapping[str, Any], port: int, lang: str) -> str:
    if check.get("ok"):
        return f"/ -> {check.get('target')}"
    target = f"http://127.0.0.1:{int(port)}"
    if lang == "zh":
        return f"未将 / 指向 {target} · 执行 `{check.get('command')}`"
    return f"/ is not mapped to {target} · run `{check.get('command')}`"


def _explain_config(check: Mapping[str, Any], lang: str) -> str:
    if check.get("ok"):
        creds = "yes" if check.get("hasCredentials") else "no"
        if lang == "zh":
            creds = "有" if check.get("hasCredentials") else "无"
            return (
                f"{CONFIG_FILENAME} 存在 · 凭据: {creds} · "
                f"publicUrl: {check.get('publicUrl')}"
            )
        return (
            f"{CONFIG_FILENAME} present · credentials: {creds} · "
            f"publicUrl: {check.get('publicUrl')}"
        )
    if not check.get("configExists"):
        return (
            f"{CONFIG_FILENAME} 不存在"
            if lang == "zh"
            else f"{CONFIG_FILENAME} missing"
        )
    if not check.get("publicUrl"):
        return (
            f"{CONFIG_FILENAME} 缺少 publicUrl"
            if lang == "zh"
            else f"{CONFIG_FILENAME} has no publicUrl"
        )
    if lang == "zh":
        return f"{CONFIG_FILENAME} 缺少凭据"
    return f"{CONFIG_FILENAME} has no credentials"


def _explain_docker(check: Mapping[str, Any], lang: str) -> str:
    optional = bool(check.get("optional", False))
    if check.get("ok"):
        if optional:
            if lang == "zh":
                return f"已就绪（可选）· {check.get('image')}（代码验收将优先使用 Docker 容器隔离）"
            return f"ready (optional) · {check.get('image')} (Docker container isolation active)"
        return f"ready · {check.get('image')}"
    reason = str(check.get("reason") or "")
    if reason == "skipped_host_mode":
        if lang == "zh":
            return "已跳过（可选，TEAMUP_REMOTE_VERIFY_MODE=host：在本机工作树运行预设 verifyCommands）"
        return "skipped (optional, TEAMUP_REMOTE_VERIFY_MODE=host: pre-approved verifyCommands run on host)"
    if reason == "invalid_image":
        if lang == "zh":
            return "TEAMUP_DOCKER_VERIFY_IMAGE 格式无效（仅允许小写镜像名且不能包含 ..）"
        return "invalid TEAMUP_DOCKER_VERIFY_IMAGE format (must be lowercase and must not contain ..)"
    if optional:
        if reason == "docker_linux_engine_required":
            os_type = str(check.get("osType") or "unknown")
            if lang == "zh":
                return (
                    f"可选，当前 Docker 引擎为 {os_type} 容器而非 Linux 容器 · "
                    "将自动回退到本机工作树运行预设 verifyCommands（切换为 Linux 容器可启用容器隔离）"
                )
            return (
                f"optional, Docker engine OSType is {os_type} (Linux engine required) · "
                "auto-falling back to host worktree for pre-approved verifyCommands "
                "(switch to Linux containers for container isolation)"
            )
        if reason == "not_installed":
            if lang == "zh":
                return (
                    "可选，未安装 · 将自动回退到本机工作树运行预设 verifyCommands"
                    f"（如需容器隔离可安装 Docker：{DOCKER_INSTALL_URL}）"
                )
            return (
                "optional, not installed · auto-falling back to host worktree for pre-approved verifyCommands "
                f"(install Docker for container isolation: {DOCKER_INSTALL_URL})"
            )
        if reason == "daemon_unavailable":
            if lang == "zh":
                return "可选，守护进程未运行 · 将自动回退到本机工作树运行预设 verifyCommands（启动 Docker Desktop/Engine 可启用容器隔离）"
            return "optional, daemon not running · auto-falling back to host worktree for pre-approved verifyCommands (start Docker Desktop/Engine for container isolation)"
        if lang == "zh":
            return (
                f"可选，镜像 {check.get('image')} 未就绪 · 将自动回退到本机工作树运行预设 verifyCommands"
                f"（如需容器隔离可执行 `{check.get('pullCommand')}`）"
            )
        return (
            f"optional, image {check.get('image')} not ready · auto-falling back to host worktree for pre-approved verifyCommands "
            f"(run `{check.get('pullCommand')}` for container isolation)"
        )
    if reason == "docker_linux_engine_required":
        os_type = str(check.get("osType") or "unknown")
        if lang == "zh":
            return f"Docker 当前使用 {os_type} 容器引擎，需要切换为 Linux 容器模式"
        return f"Docker engine OSType is {os_type}; switch Docker Desktop/Engine to Linux containers"
    if reason == "not_installed":
        if lang == "zh":
            return f"未安装 docker · 参见 {DOCKER_INSTALL_URL}"
        return f"docker not installed · see {DOCKER_INSTALL_URL}"
    if reason == "daemon_unavailable":
        if lang == "zh":
            return "docker 已安装但守护进程未运行（请启动 Docker Desktop/Engine）"
        return "docker installed but daemon is not running (start Docker Desktop/Engine)"
    if lang == "zh":
        return f"镜像 {check.get('image')} 未就绪 · 执行 `{check.get('pullCommand')}`"
    return f"image {check.get('image')} not ready · run `{check.get('pullCommand')}`"


def _explain_gateway(check: Mapping[str, Any], port: int, lang: str) -> str:
    url = f"http://127.0.0.1:{int(port)}/.well-known/oauth-protected-resource"
    if check.get("ok"):
        return (
            f"mcp_remote 已在 {url} 监听"
            if lang == "zh"
            else f"mcp_remote listening at {url}"
        )
    return (
        f"mcp_remote 未在 {url} 监听"
        if lang == "zh"
        else f"mcp_remote not listening at {url}"
    )


def _render_human(result: Mapping[str, Any], lang: str) -> str:
    checks = result.get("checks") or {}
    port = int(result.get("port") or DEFAULT_PORT)
    zh = lang == "zh"
    lines: list[str] = []
    if zh:
        lines.append(f"Team Up × Gemini Web 远程 MCP 配置向导（端口 {port}）")
        if result.get("dryRun"):
            lines.append("演练模式：仅只读探测，不会修改任何文件或凭据。")
    else:
        lines.append(f"Team Up × Gemini Web Remote MCP Setup Wizard (port {port})")
        if result.get("dryRun"):
            lines.append("Dry run: read-only checks only; no files or credentials are modified.")
    lines.append("")

    tailscale = checks.get("tailscale") or {}
    funnel = checks.get("funnel") or {}
    config = checks.get("config") or {}
    docker = checks.get("docker") or {}
    gateway = checks.get("gateway") or {}
    rows = [
        ("Tailscale", _mark(bool(tailscale.get("ok"))), _explain_tailscale(tailscale, lang)),
        ("Funnel", _mark(bool(funnel.get("ok"))), _explain_funnel(funnel, port, lang)),
        ("Config", _mark(bool(config.get("ok"))), _explain_config(config, lang)),
        (
            "Docker",
            _mark(
                bool(docker.get("ok")),
                optional=bool(docker.get("optional")) and docker.get("reason") != "invalid_image",
            ),
            _explain_docker(docker, lang),
        ),
        ("Gateway", _mark(bool(gateway.get("ok"))), _explain_gateway(gateway, port, lang)),
    ]
    for label, mark, detail in rows:
        lines.append(f"{mark} {label:<10} {detail}")

    lines.append("")
    ready = bool(result.get("ready"))
    if zh:
        lines.append(f"就绪：{'是' if ready else '否'}")
        lines.append(f"MCP 地址：{result.get('mcpUrl') or '（尚未确定，请先完成 Tailscale/Funnel）'}")
        lines.append(f"OAuth 发现地址：{result.get('oauthDiscoveryUrl') or '（尚未确定）'}")
    else:
        lines.append(f"Ready: {'yes' if ready else 'no'}")
        lines.append(f"MCP URL: {result.get('mcpUrl') or '(unknown until Tailscale/Funnel is ready)'}")
        lines.append(f"OAuth discovery URL: {result.get('oauthDiscoveryUrl') or '(unknown)'}")
    lines.append("")

    next_commands = list(result.get("nextCommands") or [])
    lines.append("下一步命令：" if zh else "Next commands:")
    if next_commands:
        for command in next_commands:
            lines.append(f"  - {command}")
    else:
        lines.append("  （无需操作，全部就绪）" if zh else "  (none — everything is ready)")
    lines.append("")

    guide = result.get("geminiConnectGuide") or {}
    steps = guide.get(lang) or guide.get("en") or []
    lines.append("Gemini 网页端接入指南：" if zh else "Gemini Web connect guide:")
    for step in steps:
        lines.append(f"  {step}")
    return "\n".join(lines)


def _port_arg(raw: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("port must be an integer") from exc
    if not (1 <= value <= 65535):
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m teamupd.remote_mcp_setup",
        description="2-minute read-only setup wizard for Team Up × Gemini Web remote MCP (Tailscale Funnel).",
    )
    parser.add_argument("--port", type=_port_arg, default=DEFAULT_PORT, help="Remote MCP gateway loopback port (default: 8767).")
    parser.add_argument("--public-url", default="", help="Explicit public HTTPS base URL (overrides Tailscale DNSName).")
    parser.add_argument("--data-dir", default="", help="Team Up data directory (default: built-in data root).")
    parser.add_argument("--dry-run", action="store_true", help="Show read-only checks and commands without changing anything.")
    parser.add_argument("--json", action="store_true", help="Print the structured result as JSON.")
    parser.add_argument("--lang", choices=("en", "zh"), default="en", help="Human output language (default: en).")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return int(code)

    raw_public = str(args.public_url or "")
    explicit_public = _normalize_public_url(raw_public) if raw_public else ""
    if raw_public and not explicit_public:
        sys.stderr.write("Invalid --public-url: must be an https:// base URL without query/fragment/credentials\n")
        return 2
    data_dir = Path(args.data_dir).expanduser() if str(args.data_dir or "").strip() else None
    try:
        result = run_setup_wizard(
            port=int(args.port),
            public_url=explicit_public,
            data_dir=data_dir,
            dry_run=bool(args.dry_run),
        )
    except ValueError as exc:
        sys.stderr.write(f"Invalid setup option: {exc}\n")
        return 2

    if args.json:
        _emit_stdout(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _emit_stdout(_render_human(result, str(args.lang)))
    return 0 if result.get("ready") else 1


def _emit_stdout(text: str) -> None:
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write((text + "\n").encode("utf-8"))
        buffer.flush()
    else:
        print(text)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
