"""Bounded, credential-free CLI compatibility probes for a held executable."""
from __future__ import annotations

from collections import OrderedDict
import os
from pathlib import Path
import re
import tempfile
import threading
import time

from .headless_job import run_headless_process

_FLAGS = {
    "antigravity": ("--print", "--output-format", "--model", "--effort", "--mode", "--sandbox",
                    "--disable-slash-commands", "--conversation", "--add-dir"),
    "kimicode": ("--prompt", "--output-format", "--model", "--session", "--add-dir"),
    "codex": ("--json", "--skip-git-repo-check", "--sandbox", "--model",
              "--config", "--cd", "--ephemeral", "--color"),
    "opencode": ("--format", "--model", "--session"),
    "dsh": ("--profile", "--json", "--permission-mode", "--approval-policy", "--add-dir", "--session-id", "--patch"),
    "zcode": ("-p", "--output-format", "--cwd", "--mode", "--resume"),
}
_VERSION = re.compile(r"(?<![0-9A-Za-z.])[vV]?([0-9]{1,5}(?:\.[0-9]{1,6}){1,3}(?:-(?:alpha|beta|rc)(?:\.[0-9]{1,4}){0,2})?)(?![0-9A-Za-z.+-])")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_SYSTEM_ENV = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PROGRAMFILES", "PROGRAMFILES(X86)",
               "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "SYSTEMTEMP"}
_cache = OrderedDict()
_lock = threading.Lock()


def _prefix(role, cli):
    if role == "dsh":
        entry = cli.parent / "resources/app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js"
        return [str(cli), "--expose-internals", str(entry)]
    if role == "zcode":
        return [str(cli), str(cli.parent / "resources/glm/zcode.cjs")]
    return [str(cli)]


def _probe_output(argv, directory, env):
    result = run_headless_process(argv, directory, timeout=6, output_limit=64 * 1024, env=env)
    if result.status != "exited" or result.exit_code != 0:
        raise ValueError("cli_incompatible_flags")
    return _ANSI.sub("", (result.stdout + b"\n" + result.stderr).decode("utf-8", "replace"))


def _has_flag(help_text, flag):
    return bool(re.search(r"(?<![\w-])" + re.escape(flag) + r"(?![\w-])", help_text))


def observe_cli_contract(role, cli):
    """Read the version and advertised flags in a temporary non-user profile."""
    if role not in _FLAGS:
        raise ValueError("cli_incompatible_flags")
    prefix = _prefix(role, cli)
    try:
        with tempfile.TemporaryDirectory(prefix="teamup-cli-readonly-", ignore_cleanup_errors=True) as temp:
            directory = Path(temp)
            env = {key: val for key, val in os.environ.items() if key.upper() in _SYSTEM_ENV}
            system = Path(env.get("SystemRoot", env.get("SYSTEMROOT", r"C:\Windows")))
            env.update(PATH=str(system / "System32"), NO_COLOR="1", TERM="dumb",
                       USERPROFILE=temp, HOME=temp, APPDATA=temp, LOCALAPPDATA=temp,
                       TEMP=temp, TMP=temp, HOMEDRIVE=directory.drive, HOMEPATH=str(directory)[len(directory.drive):])
            if role == "kimicode":
                env["KIMI_CODE_HOME"] = str(directory / ".kimi-code")
            if role in ("dsh", "zcode"):
                env["ELECTRON_RUN_AS_NODE"] = "1"
            version_text = _probe_output(prefix + ["--version"], directory, env)
            versions = set(_VERSION.findall(version_text))
            if len(versions) != 1:
                raise ValueError("cli_incompatible_flags")
            help_args = {"codex": ["exec"], "opencode": ["run"]}.get(role, [])
            help_text = _probe_output(prefix + help_args + ["--help"], directory, env)
            if role == "codex":
                resume_help = _probe_output(prefix + ["exec", "resume", "--help"], directory, env)
                if not all(_has_flag(resume_help, flag) for flag in
                           ("--json", "--skip-git-repo-check", "--model", "--config")):
                    raise ValueError("cli_incompatible_flags")
            if role == "opencode":
                root_help = _probe_output(prefix + ["--help"], directory, env)
                if not _has_flag(root_help, "--standalone"):
                    raise ValueError("cli_incompatible_flags")
            if role == "dsh":
                # The root help documents profile and patch. Headless help
                # documents the flags passed through to that profile.
                help_text += _probe_output(prefix + ["--profile", "headless", "--help"], directory, env)
            if role == "zcode" and not _has_flag(help_text, "--output-format"):
                # 0.18.3 parses this option in its strict CLI parser without
                # documenting it in --help. Check that unknown options really
                # fail before trusting a successful help invocation.
                control = run_headless_process(prefix + ["--teamup-invalid-probe-flag", "--help"],
                                               directory, timeout=6, output_limit=64 * 1024, env=env)
                if control.status != "exited" or control.exit_code == 0:
                    raise ValueError("cli_incompatible_flags")
                _probe_output(prefix + ["--output-format", "stream-json", "--help"], directory, env)
                help_text += "\n--output-format\n"
            if not all(_has_flag(help_text, flag) for flag in _FLAGS[role]):
                raise ValueError("cli_incompatible_flags")
            return versions.pop()
    except (OSError, ValueError):
        raise ValueError("cli_incompatible_flags") from None


_NEGATIVE_CACHE_TTL_SEC = 30.0


def verified_cli_version(role, identity):
    """Probe only changed verified bytes. Cache syntax results, with bounded TTL on failures."""
    current = identity["version"]
    if identity["trust_mode"] == "pinned_sha256" and current != "unprobed":
        return current
    key = (role, identity["pin_digest"])
    now = time.monotonic()
    with _lock:
        entry = _cache.get(key)
        need_probe = (
            entry is None
            or (entry[0] is None and (now - entry[1]) >= _NEGATIVE_CACHE_TTL_SEC)
        )
        if need_probe:
            if len(_cache) >= 48 and key not in _cache:
                _cache.popitem(last=False)
            try:
                _cache[key] = (observe_cli_contract(role, identity["path"]), time.monotonic())
            except ValueError:
                _cache[key] = (None, time.monotonic())
        version = _cache[key][0]
    if version is None:
        raise ValueError("cli_incompatible_flags")
    return version
