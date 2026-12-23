"""Version-bound SKILL.md loader and per-CLI minimum version gate for Team Up v0.7.2.

The bundled ``SKILL.md`` at the repository root is the single source of truth for
external lead agents. This module keeps the compatibility baseline (minimum
supported SemVer per built-in CLI role) and evaluates detected local CLI
versions without ever blocking unrecognised wrappers or test stubs.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
from typing import Any

__all__ = [
    "CLI_MIN_VERSIONS",
    "CLI_UPGRADE_HINTS",
    "parse_semver",
    "evaluate_cli_version",
    "detect_cli_version",
    "evaluate_all_cli_versions",
    "load_bundled_skill_markdown",
]

# Conservative lower bounds for built-in CLI adapters. Bump deliberately when a
# newer flag/stream contract becomes required by an adapter.
CLI_MIN_VERSIONS: dict[str, str] = {
    "codex": "0.100.0",
    "opencode": "0.1.0",
    "kimicode": "0.5.0",
    "zcode": "0.1.0",
    "dsh": "0.1.0",
    "antigravity": "0.1.0",
    "claude": "1.0.0",
    "codebuddy": "1.0.0",
    "gemini": "0.1.0",
}

# Actionable upgrade hints surfaced when a role's CLI is older than its baseline.
CLI_UPGRADE_HINTS: dict[str, str] = {
    "codex": "npm install -g @openai/codex@latest",
    "opencode": "npm install -g opencode-ai@latest",
    "kimicode": "uv tool upgrade kimi-cli",
    "zcode": "从 Z-Code 官方发布页下载并覆盖安装最新版后重新运行 zcode --version",
    "dsh": "从 DeepSeek Harness 官方发布页下载并覆盖安装最新版后重新运行 dsh --version",
    "antigravity": "更新 Antigravity CLI（agy）到最新版后运行 agy --version 确认",
    "claude": "npm install -g @anthropic-ai/claude-code@latest",
    "codebuddy": "npm install -g @tencent-ai/codebuddy-code@latest",
    "gemini": "npm install -g @google/gemini-cli@latest",
}

# Matches major.minor[.patch] with optional prerelease/build suffixes, surrounded
# by non-version characters so arbitrary prose like "codex-cli 0.179.0-alpha.5.1"
# or "v2.6.1" yields the exact SemVer core. Digit runs are bounded to avoid
# pathological int() conversions on junk output.
_SEMVER_RE = re.compile(
    r"(?<![0-9A-Za-z.])[vV]?"
    r"([0-9]{1,9})\.([0-9]{1,9})(?:\.([0-9]{1,9}))?"
    r"(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?"
    r"(?:\+[0-9A-Za-z][0-9A-Za-z.-]*)?"
    r"(?![0-9A-Za-z.+-])"
)


def parse_semver(raw: str) -> tuple[int, int, int] | None:
    """Extract ``(major, minor, patch)`` from real CLI version output.

    Returns ``None`` for non-strings, empty input, ``"local"``/``"unknown"`` and
    any text without a SemVer-shaped token, so local wrapper scripts and test
    stubs are never misclassified as outdated.
    """
    if not isinstance(raw, str):
        return None
    match = _SEMVER_RE.search(raw)
    if match is None:
        return None
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3) or 0)
    return major, minor, patch


def evaluate_cli_version(
    role: str,
    detected_version: str,
    *,
    min_versions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Evaluate one CLI role against the minimum compatible version baseline.

    Only a parseable detected version that is strictly below a declared,
    parseable minimum is blocked. Missing baselines or unparseable detections
    are reported as ``unverified`` and allowed through.
    """
    table: Mapping[str, str] = CLI_MIN_VERSIONS if min_versions is None else min_versions
    role_key = str(role or "").strip().lower()
    detected_text = str(detected_version or "").strip()
    if role_key in table:
        min_raw: Any = table[role_key]
    else:
        min_raw = None
        for key, value in table.items():
            if str(key).strip().lower() == role_key:
                min_raw = value
                break
    min_text = str(min_raw or "").strip()
    upgrade = CLI_UPGRADE_HINTS.get(role_key, "")

    min_parsed = parse_semver(min_text) if min_text else None
    detected_parsed = parse_semver(detected_text)

    if min_parsed is None:
        status = "unverified"
        blocked = False
        if min_text:
            message = f"{role_key} CLI 最低兼容版本配置无效（{min_text}），已跳过版本门禁"
        else:
            message = f"未声明 {role_key} CLI 的最低兼容版本，已跳过版本门禁"
    elif detected_parsed is None:
        status = "unverified"
        blocked = False
        shown = detected_text or "空"
        message = f"无法识别 {role_key} CLI 版本（{shown}），已跳过版本门禁"
    elif detected_parsed < min_parsed:
        status = "outdated"
        blocked = True
        message = (
            f"{role_key} CLI 版本 {detected_text or '未知'} 低于最低兼容版本 {min_text}"
            + (f"，请升级：{upgrade}" if upgrade else "，请升级后重试")
        )
    else:
        status = "ok"
        blocked = False
        message = f"{role_key} CLI 版本 {detected_text or '未知'} 满足最低兼容版本 {min_text}"

    return {
        "role": role_key,
        "detectedVersion": detected_text,
        "minVersion": min_text,
        "status": status,
        "blocked": blocked,
        "upgradeCommand": upgrade,
        "message": message,
    }


_VERSION_CACHE_MAX = 64
_VERSION_CACHE: OrderedDict[tuple[tuple[str, ...], tuple[tuple[str, int, int], ...]], str] = OrderedDict()
_VERSION_CACHE_LOCK = threading.Lock()
_TRUE_ENV_VALUES = frozenset(("1", "true", "yes"))


def _env_flag_truthy(env: Mapping[str, str] | None, key: str) -> bool:
    if not isinstance(env, Mapping):
        return False
    return str(env.get(key) or "").strip().lower() in _TRUE_ENV_VALUES


def _stat_file_or_asar(raw_path: str) -> tuple[str, int, int] | None:
    text = str(raw_path or "").strip()
    if not text or text.startswith("-"):
        return None
    candidate = Path(text)
    try:
        st = os.stat(candidate)
        if stat.S_ISREG(st.st_mode):
            return (text, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        pass
    for parent in candidate.parents:
        if parent.name.lower().endswith(".asar"):
            try:
                st = os.stat(parent)
                if stat.S_ISREG(st.st_mode):
                    return (str(parent), int(st.st_mtime_ns), int(st.st_size))
            except OSError:
                break
            break
    return None


def detect_cli_version(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 2.5,
) -> str:
    """Best-effort real CLI version probe with sandbox skip and stat-keyed cache."""
    args = [str(x) for x in (argv or ())]
    if not args:
        return ""
    if (
        _env_flag_truthy(env, "TEAMUP_SANDBOX")
        or _env_flag_truthy(env, "TEAMUP_SKIP_CLI_VERSION_PROBE")
        or _env_flag_truthy(os.environ, "TEAMUP_SANDBOX")
        or _env_flag_truthy(os.environ, "TEAMUP_SKIP_CLI_VERSION_PROBE")
    ):
        return ""
    try:
        st = os.stat(Path(args[0]))
    except OSError:
        return ""
    if not stat.S_ISREG(st.st_mode):
        return ""
    stat_entries: list[tuple[str, int, int]] = [(args[0], int(st.st_mtime_ns), int(st.st_size))]
    for extra_arg in args[1:]:
        fp = _stat_file_or_asar(extra_arg)
        if fp is not None:
            stat_entries.append(fp)
    cache_key = (tuple(args), tuple(stat_entries))
    with _VERSION_CACHE_LOCK:
        cached = _VERSION_CACHE.get(cache_key)
        if cached is not None:
            _VERSION_CACHE.move_to_end(cache_key)
            return cached
    probe_env = dict(env) if env is not None else None
    version = ""
    ok = False
    try:
        proc = subprocess.run(
            args,
            env=probe_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
        if proc.returncode == 0:
            raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
            for raw_line in raw.splitlines():
                line = raw_line.strip()
                if line:
                    version = line[:120]
                    ok = True
                    break
    except Exception:
        version = ""
        ok = False
    if ok and version:
        with _VERSION_CACHE_LOCK:
            _VERSION_CACHE[cache_key] = version
            _VERSION_CACHE.move_to_end(cache_key)
            while len(_VERSION_CACHE) > _VERSION_CACHE_MAX:
                _VERSION_CACHE.popitem(last=False)
    return version


def _entry_role_and_version(entry: Any, fallback_role: str) -> tuple[str, str]:
    role = fallback_role
    version: Any = ""
    if isinstance(entry, Mapping):
        raw_role = entry.get("role")
        if isinstance(raw_role, str) and raw_role.strip():
            role = raw_role.strip()
        version = entry.get("version")
        if version is None:
            version = entry.get("detectedVersion", "")
    else:
        raw_role = getattr(entry, "role", "")
        if isinstance(raw_role, str) and raw_role.strip():
            role = raw_role.strip()
        version = getattr(entry, "version", "")
    if version is None:
        version = ""
    elif not isinstance(version, str):
        version = str(version)
    return role, version


def evaluate_all_cli_versions(clis: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Evaluate every entry of a role -> HostCliInfo/dict mapping."""
    results: dict[str, dict[str, Any]] = {}
    for key, entry in (clis or {}).items():
        fallback_role = str(key)
        role, version = _entry_role_and_version(entry, fallback_role)
        results[fallback_role] = evaluate_cli_version(role, version)
    return results


def load_bundled_skill_markdown(repo_root: Path | None = None) -> str:
    """Read the version-bound ``SKILL.md`` from the repository root as UTF-8."""
    if repo_root is not None:
        root = Path(repo_root).expanduser()
    else:
        from . import resolve_runtime_root
        root = resolve_runtime_root()
    skill_path = root / "SKILL.md"
    if not skill_path.is_file():
        raise FileNotFoundError(f"未找到版本绑定派单规范 SKILL.md：{skill_path}")
    return skill_path.read_text(encoding="utf-8")
