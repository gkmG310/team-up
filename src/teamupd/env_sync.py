from __future__ import annotations

import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
from typing import Any, Callable, MutableMapping


_WINDOWS_ENVIRONMENT_KEYS = (
    (
        "HKLM",
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
    ),
    ("HKCU", "Environment"),
)
_WINDOWS_COMMON_RELATIVE = (".local/bin", ".opencode/bin", ".kimi-code/bin")
_POSIX_COMMON_ABSOLUTE = ("/opt/homebrew/bin", "/usr/local/bin")
_POSIX_COMMON_RELATIVE = (".local/bin", ".cargo/bin", ".opencode/bin", ".kimi-code/bin")
_EXPAND_VARIABLE = re.compile(r"%([^%]+)%")
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")
_POSIX_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
_PATH_BEGIN = "__TEAMUP_PATH_BEGIN__"
_PATH_END = "__TEAMUP_PATH_END__"

PARENT_AGENT_SESSION_ENV_VARS = frozenset({
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_SSE_PORT",
    "CODEX_THREAD_ID",
    "CODEX_SANDBOX_NETWORK_DISABLED",
    "CODEX_MANAGED_BY_NPM",
    "OPENCODE_SESSION_ID",
    "KIMI_SESSION_ID",
    "DSH_SESSION_ID",
    "ZCODE_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
})


def _env_key(key: Any) -> str:
    text = str(key)
    return text.casefold() if os.name == "nt" else text


def _env_strip_keys(preserve: Any, extra_strip: Any) -> tuple[set[str], set[str]]:
    preserved = {_env_key(key) for key in preserve}
    stripped = {_env_key(key) for key in (*PARENT_AGENT_SESSION_ENV_VARS, *extra_strip)}
    return preserved, stripped - preserved


def strip_parent_agent_session_env(
    env: MutableMapping[str, str] | None = None,
    *,
    preserve: Any = (),
    extra_strip: Any = (),
) -> dict[str, str]:
    source = os.environ if env is None else env
    _, stripped = _env_strip_keys(preserve, extra_strip)
    return {
        str(key): str(value)
        for key, value in source.items()
        if _env_key(key) not in stripped
    }


def sanitize_process_env_inplace(
    env: MutableMapping[str, str] | None = None,
    *,
    preserve: Any = (),
) -> list[str]:
    target = os.environ if env is None else env
    _, stripped = _env_strip_keys(preserve, ())
    removed: list[str] = []
    for key in list(target):
        if _env_key(key) in stripped:
            removed.append(str(key))
            del target[key]
    return removed


def windows_no_window_kwargs() -> dict[str, Any]:
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


def _default_registry_reader(root: str, subkey: str) -> tuple[str, int]:
    import winreg

    hive = winreg.HKEY_LOCAL_MACHINE if root == "HKLM" else winreg.HKEY_CURRENT_USER
    with winreg.OpenKey(hive, subkey) as key:
        return winreg.QueryValueEx(key, "Path")


def _expand_windows_value(value: str, env: MutableMapping[str, str]) -> str:
    lowered = {str(key).lower(): str(item) for key, item in env.items()}

    def replace(match: re.Match[str]) -> str:
        return lowered.get(match.group(1).lower(), match.group(0))

    return _EXPAND_VARIABLE.sub(replace, value)


def _valid_path_entry(value: Any, *, windows: bool) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if windows and len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        value = value[1:-1].strip()
    if not value or value.startswith(("\\\\", "//")):
        return ""
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return ""
    if windows:
        return value if _WINDOWS_ABSOLUTE.match(value) else ""
    return value if posixpath.isabs(value) else ""


def _path_key(env: MutableMapping[str, str], windows: bool) -> str:
    if "PATH" in env:
        return "PATH"
    if windows:
        for key in env:
            if str(key).lower() == "path":
                return key
    return "PATH"


def _append_unique(target: list[str], seen: set[str], candidates: Any, *, windows: bool) -> int:
    added = 0
    for candidate in candidates:
        clean = _valid_path_entry(candidate, windows=windows)
        identity = clean.casefold() if windows else clean
        if clean and identity not in seen:
            target.append(clean)
            seen.add(identity)
            added += 1
    return added


def _existing_directories(candidates: list[Path]) -> list[str]:
    result = []
    for candidate in candidates:
        try:
            if candidate.is_dir() and not candidate.is_symlink():
                result.append(str(candidate))
        except OSError:
            continue
    return result


def _windows_path_candidates(
    env: MutableMapping[str, str],
    registry_reader: Callable[[str, str], Any],
    home_dir: Path,
) -> tuple[list[str], list[str]]:
    values: list[str] = []
    errors: list[str] = []
    for root, subkey in _WINDOWS_ENVIRONMENT_KEYS:
        try:
            raw = registry_reader(root, subkey)
            if isinstance(raw, tuple):
                raw, _value_type = raw
            if raw is None:
                continue
            value = str(raw)
            if "%" in value:
                value = _expand_windows_value(value, env)
            values.extend(value.split(";"))
        except (OSError, ValueError, TypeError):
            errors.append(f"{root.lower()}_unavailable")

    common = [home_dir / relative for relative in _WINDOWS_COMMON_RELATIVE]
    for variable in ("APPDATA", "LOCALAPPDATA"):
        base = env.get(variable, "")
        if not base:
            continue
        if variable == "APPDATA":
            common.append(Path(base) / "npm")
        else:
            common.append(Path(base) / "Programs" / "ai.opencode.desktop")
    values.extend(_existing_directories(common))
    return values, errors


def _select_login_shell(env: MutableMapping[str, str], platform_name: str) -> str:
    configured = str(env.get("SHELL") or "")
    if (
        posixpath.basename(configured) in _POSIX_SHELLS
        and posixpath.isabs(configured)
        and os.path.isfile(configured)
        and os.access(configured, os.X_OK)
    ):
        return configured
    if platform_name == "darwin":
        return "/bin/zsh"
    if platform_name.startswith("linux"):
        return "/bin/bash" if os.path.isfile("/bin/bash") else "/bin/sh"
    return "/bin/sh"


def _run_login_shell(
    shell_runner: Callable[..., Any],
    shell: str,
    env: MutableMapping[str, str],
    timeout_sec: float,
) -> Any:
    clean_env = strip_parent_agent_session_env(
        env,
        extra_strip=("TEAMUP_CLI_TOKEN", "NODE_OPTIONS"),
    )
    return shell_runner(
        [shell, "-l", "-c", 'printf "__TEAMUP_PATH_BEGIN__%s__TEAMUP_PATH_END__" "$PATH"'],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
        env=clean_env,
    )


def sync_login_path(
    *,
    env: MutableMapping[str, str] | None = None,
    platform_name: str | None = None,
    shell_runner: Callable[..., Any] | None = None,
    registry_reader: Callable[[str, str], Any] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    timeout_sec: float = 3.0,
) -> dict[str, Any]:
    target_env = os.environ if env is None else env
    platform = platform_name or ("nt" if os.name == "nt" else sys.platform)
    windows = platform == "nt"
    home = Path(home_dir) if home_dir is not None else Path.home()
    key = _path_key(target_env, windows)
    separator = ";" if windows else ":"
    original = str(target_env.get(key, "")).split(separator)
    clean_path: list[str] = []
    seen: set[str] = set()
    _append_unique(clean_path, seen, original, windows=windows)
    existing_count = len(clean_path)
    added_count = 0
    synced = False
    source = "fallback"
    errors: list[str] = []

    if windows:
        candidates, registry_errors = _windows_path_candidates(
            target_env, registry_reader or _default_registry_reader, home
        )
        added_count = _append_unique(clean_path, seen, candidates, windows=True)
        synced = len(registry_errors) < len(_WINDOWS_ENVIRONMENT_KEYS)
        source = "windows_registry" if synced else "fallback"
        errors.extend(registry_errors)
    else:
        runner = shell_runner or subprocess.run
        shell = _select_login_shell(target_env, platform)
        shell_candidates: list[str] = []
        try:
            result = _run_login_shell(runner, shell, target_env, timeout_sec)
            if int(getattr(result, "returncode", 1)) != 0:
                errors.append("shell_failed")
            else:
                output = getattr(result, "stdout", "")
                if isinstance(output, bytes):
                    output = output.decode("utf-8", errors="replace")
                if not isinstance(output, str) or not output:
                    errors.append("shell_empty")
                else:
                    begin = output.find(_PATH_BEGIN)
                    end = output.find(_PATH_END, begin + len(_PATH_BEGIN)) if begin >= 0 else -1
                    if begin < 0 or end < 0:
                        errors.append("shell_invalid")
                        output = ""
                    else:
                        output = output[begin + len(_PATH_BEGIN) : end]
                    if begin >= 0 and end >= 0:
                        if not output:
                            errors.append("shell_empty")
                        else:
                            shell_candidates = output.split(":")
                            synced = True
                            source = "login_shell"
        except subprocess.TimeoutExpired:
            errors.append("shell_timeout")
        except (OSError, ValueError, TypeError):
            errors.append("shell_failed")

        if not synced:
            common = [Path(path) for path in _POSIX_COMMON_ABSOLUTE]
            common.extend(home / relative for relative in _POSIX_COMMON_RELATIVE)
            shell_candidates.extend(_existing_directories(common))
        added_count = _append_unique(clean_path, seen, shell_candidates, windows=False)

    target_env[key] = separator.join(clean_path)
    return {
        "synced": synced,
        "source": source,
        "addedCount": added_count,
        "existingCount": existing_count,
        "error": ",".join(dict.fromkeys(errors)),
    }
