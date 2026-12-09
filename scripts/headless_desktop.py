"""Pull approved CLI jobs as the original, unelevated Windows desktop user."""
from __future__ import annotations

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession.admin_auth import (
    active_console_session_id, call_admin_pipe, directory_physical_identity,
    get_current_windows_token_identity, load_coordinator_client, verify_protected_path,
)
from trisession.core import digest
from trisession.cli_trust import verified_cli
from trisession.cli_contract import verified_cli_version
from trisession.headless_coordinator import (
    ALL_ROLES, HEX, IDLE_WAIT_SECONDS, OPTIONAL_ROLES, ROLES, RUN_TIMEOUT, SUPPORTED_CLI_ROLES, cli_identity_is_valid,
)
from trisession.headless_job import HeadlessProcessResult, JobDrainUnverified, JobLaunchUnstarted, run_headless_process
from trisession import cc_switch_engine, model_probe, verify_hooks
from trisession.model_probe import (
    ANTIGRAVITY_EXE, REASONING_EFFORTS, ROLE_CLI_FLAGS, ROLE_EFFORT_OVERRIDES, _model_entry, _probe_dsh_headless,
    probe_host_models, validate_effort_override, validate_model_override,
)
from trisession.readable_diff import redact_secrets_only
from trisession.ops_engine import cli_version_label

WORKER_STATIC_PREFIX = (
    "Non-interactive Team up job approved for direct execution. Do not ask clarifying questions or wait "
    "for replies. Use reasonable assumptions and make the requested file changes in this worktree now. "
    "Apply this instruction in place of any interactive preference to ask questions first. "
    "Modify files only in this working directory. "
    "Leave the changes in the worktree for Team up to seal and commit. Do not commit, push, "
    "change the main repository, or act on any other task. "
    "Never fabricate global type declarations (such as shims.d.ts or declare namespace/module stubs) "
    "or mock away required checks to bypass missing dependencies like node_modules; if a required "
    "dependency or toolchain is unavailable in this isolated worktree, stop and report dependency_missing clearly. "
)
OPENCODE_STATIC_PREFIX = (
    "Non-interactive zero-context OpenCode CLI job approved for direct execution. "
    "Do not inherit prior desktop sessions or ask clarifying questions. "
    "Never fabricate global shims.d.ts/declare namespace stubs to bypass missing dependencies; "
    "report dependency_missing clearly if required toolchains are absent. "
)
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._:-]{3,127}$")
_BASE_OID_RE = re.compile(r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
SESSION_REUSE_MAX_TURNS = 4
SESSION_REUSE_CONTEXT_CAP = 0.70


CLI_PATHS = {
    "antigravity": ANTIGRAVITY_EXE,
    "kimicode": ".kimi-code/bin/kimi.exe",
}
OPT_IN_CLI_PATHS = {
    "opencode": ".opencode/bin/opencode.exe",
}
OPT_IN_ALT_PATHS = {
    "opencode": (
        ".opencode/bin/opencode.exe",
        "AppData/Local/Programs/ai.opencode.desktop/resources/opencode-cli.exe",
    ),
}
_SESSION_REUSE_ROLES = ("antigravity", "kimicode", "codex", "opencode", "dsh", "zcode")

_UTF8_CHILD_ENV = {
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "NO_COLOR": "1",
    "FORCE_COLOR": "0",
    "TERM": "dumb",
}


def _sanitize_cli_text(value: object) -> str:
    text = str(value or "")
    cleaned = "".join(ch if ch >= " " or ch in ("\t", "\n", "\r") else " " for ch in text)
    return re.sub(r"[\r\n\t]+", " ", cleaned).strip()


def _utf8_child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(_UTF8_CHILD_ENV)
    return env


def _child_env(role: str, *, zcode_profile: Path | None = None, zcode_config: Path | None = None,
               zcode_executable: Path | None = None, kimi_effort: str | None = None) -> dict[str, str]:
    env = _utf8_child_env()
    for key in (
        "ELECTRON_RUN_AS_NODE", "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS",
        "NODE_V8_COVERAGE", "PYTHONSTARTUP", "PYTHONPATH", "ELECTRON_NO_ASAR",
    ):
        env.pop(key, None)
    if os.name == "nt":
        existing_pytest = env.get("PYTEST_ADDOPTS", "").strip()
        if "no:xonsh" not in existing_pytest:
            env["PYTEST_ADDOPTS"] = f"{existing_pytest} -p no:xonsh".strip() if existing_pytest else "-p no:xonsh"
    if role in ("dsh", "zcode"):
        env["ELECTRON_RUN_AS_NODE"] = "1"
    if role == "kimicode":
        env.pop("KIMI_MODEL_THINKING_EFFORT", None)
        if kimi_effort is not None:
            env["KIMI_MODEL_THINKING_EFFORT"] = kimi_effort
    if role == "zcode":
        if zcode_profile is None or not zcode_profile.is_dir():
            raise ValueError("Z-Code CLI requires an isolated deployment profile")
        personal = zcode_profile / ".zcode" / "v2" / "provider_config.json"
        identity = directory_physical_identity(str(personal))
        if (identity.get("hasReparseAncestor") or Path(identity.get("realPath", "")) != personal
                or (personal.exists() and (not personal.is_file() or personal.stat().st_nlink != 1))):
            raise ValueError("Z-Code personal provider config is outside the isolated profile")
        if zcode_config is not None:
            copy_identity = directory_physical_identity(str(zcode_config))
            if (zcode_config.parent.parent != personal.parent or zcode_config.name != personal.name
                    or not zcode_config.parent.name.startswith("teamup-effort-")
                    or copy_identity.get("hasReparseAncestor") or Path(copy_identity.get("realPath", "")) != zcode_config
                    or not zcode_config.is_file() or zcode_config.stat().st_nlink != 1):
                raise ValueError("bad_model_override")
        env.pop("ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE", None)
        env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = str(_zcode_provider_file(zcode_executable or _zcode_expected_exe()))
        env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"] = str(zcode_config or personal)
        env["ZCODE_DATA_BASE_DIR"] = str(zcode_profile)
        env["ZCODE_STORAGE_DIR"] = str(zcode_profile / ".zcode")
    return env


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1048576):
            h.update(chunk)
    return h.hexdigest()


def _dsh_cli_js(executable: Path) -> Path:
    return executable.parent / "resources" / "app.asar" / "dsh" / "node_modules" / "@deepseek-ai" / "dsh-desktop-host" / "lib" / "cli.js"


def _zcode_expected_exe() -> Path:
    return Path(r"D:\Zcode\ZCode.exe")


def _zcode_cli_js(executable: Path) -> Path:
    return executable.parent / "resources" / "glm" / "zcode.cjs"


def _zcode_provider_file(executable: Path) -> Path:
    return executable.parent / "resources" / "config" / "provider" / "zcode-builtin.json"


def _stable_pinned_spec(run: dict) -> dict[str, Any]:
    write_paths = run.get("writePaths")
    if write_paths is not None and (not isinstance(write_paths, list) or not all(
        isinstance(path, str) and _sanitize_cli_text(path) == path for path in write_paths
    )):
        raise ValueError("invalid approved write paths")
    return {
        "taskId": _sanitize_cli_text(run.get("taskId")),
        "title": _sanitize_cli_text(run.get("title")),
        "scope": _sanitize_cli_text(run.get("scope")),
        "taskRole": _sanitize_cli_text(run.get("taskRole")),
        **({"writePaths": write_paths,
            "writeRule": "Write only the listed paths or descendants of a listed directory. Leave other files untouched."}
           if write_paths else {}),
    }


def prefix_fingerprint(role: str, run: dict) -> str:
    """Compute stable SHA-256 fingerprint for KV cache prefix consistency per role & task."""
    prefix = OPENCODE_STATIC_PREFIX if role == "opencode" else WORKER_STATIC_PREFIX
    spec_json = json.dumps(_stable_pinned_spec(run if isinstance(run, dict) else {}),
                           ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256((prefix + spec_json).encode("utf-8")).hexdigest()


def _norm_ws_path(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return os.path.normcase(os.path.normpath(text))


_STALE_SESSION_STDERR_RE = re.compile(
    r"(?:error: )?(?:(?:session|thread|conversation) (?:not found|expired)"
    r"|(?:invalid|unknown) session|no such (?:conversation|session|thread))", re.IGNORECASE,
)


def _snapshot_worktree_state(workspace, deadline, cancelled, readonly_mounts=None):
    """An unobservable tree cannot authorize a second process."""
    try:
        return verify_hooks.compute_worktree_content_sha256(
            workspace, deadline_mono=deadline, cancelled=cancelled, include_layout=True,
            **({"readonly_mounts": readonly_mounts} if readonly_mounts else {}),
        )
    except (verify_hooks.VerifyHookError, OSError):
        return None


def _valid_resume_session_id(role: str, run: dict) -> str:
    if role not in _SESSION_REUSE_ROLES or not isinstance(run, dict):
        return ""
    raw_sid = run.get("resumeSessionId")
    if not isinstance(raw_sid, str):
        return ""
    sid = raw_sid.strip()
    if not _SAFE_SESSION_ID_RE.fullmatch(sid):
        return ""
    if str(run.get("resumeTaskId") or "") != str(run.get("taskId") or ""):
        return ""
    ws_norm = _norm_ws_path(run.get("workspace"))
    resume_ws_norm = _norm_ws_path(run.get("resumeWorkspace"))
    if not ws_norm or not resume_ws_norm or resume_ws_norm != ws_norm:
        return ""
    raw_ctx = run.get("contextRatio", 0.0)
    raw_init_ctx = run.get("initialContextRatio", 0.0)
    for val in (raw_ctx, raw_init_ctx):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not (0 <= val <= 1):
            return ""
    if max(float(raw_ctx), float(raw_init_ctx)) >= SESSION_REUSE_CONTEXT_CAP:
        return ""
    turns = run.get("resumeTurns", 0)
    if type(turns) is not int or not 0 <= turns < SESSION_REUSE_MAX_TURNS:
        return ""
    return sid


def _zero_context_handoff_prompt(run: dict) -> str:
    handoff = run.get("handoff")
    if isinstance(handoff, dict) and isinstance(handoff.get("sections"), list) and len(handoff["sections"]) == 5:
        parts = []
        for section in handoff["sections"]:
            if not isinstance(section, dict):
                continue
            title = _sanitize_cli_text(section.get("title") or section.get("key") or "")
            items = "；".join(_sanitize_cli_text(item) for item in (section.get("items") or []) if item)
            if title and items:
                parts.append(f"[{title}] {items}")
        if len(parts) == 5:
            return OPENCODE_STATIC_PREFIX + " | ".join(parts)
    payload = _stable_pinned_spec(run)
    return (
        OPENCODE_STATIC_PREFIX
        + f"[目标] 执行 {payload['taskId']} ({payload['title']})：{payload['taskRole']} "
        "| [相关文件] 仅限当前隔离工作树 "
        "| [已完成进展] 零上下文全新启动 "
        "| [真实约束] 仅修改当前工作树，禁止 git commit/push "
        f"| [已定决策] 范围：{payload['scope']} "
        + json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )


def _measure_worker_context_ratio(stdout_bytes: bytes, cumulative_chars: int, initial_ratio: float = 0.0) -> float:
    """Measure real worker context ratio from CLI usage fields if present, falling back to transcript pressure."""
    ratio = max(0.0, min(1.0, float(initial_ratio or 0.0)))
    measured = False
    try:
        text = stdout_bytes.decode("utf-8", errors="ignore")
    except Exception:
        text = ""
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        for key in ("contextRatio", "context_ratio"):
            val = obj.get(key)
            if type(val) in (int, float) and 0.0 <= float(val) <= 1.0:
                measured = True
                ratio = max(ratio, float(val))
        usage = obj.get("usage")
        if not isinstance(usage, dict) and obj.get("event") == "result" and isinstance(obj.get("result"), dict):
            usage = obj["result"].get("usage")
        if isinstance(usage, dict):
            u_ratio = usage.get("context_ratio", usage.get("contextRatio"))
            if type(u_ratio) in (int, float) and 0.0 <= float(u_ratio) <= 1.0:
                measured = True
                ratio = max(ratio, float(u_ratio))
            inp = usage.get("input_tokens")
            win = usage.get("context_window")
            if type(inp) is int and type(win) is int and win > 0 and inp >= 0:
                measured = True
                ratio = max(ratio, min(1.0, inp / float(win)))
    if not measured:
        ratio = max(ratio, min(1.0, max(0.0, cumulative_chars / 120000.0)))
    return round(ratio, 4)


def _dsh_model_patch(run):
    catalog = _probe_dsh_headless(Path.home())
    if not catalog:
        if "requestedModel" in run or "requestedEffort" in run:
            raise ValueError("bad_model_override")
        return None
    mid = run.get("requestedModel", catalog["defaultModel"])
    avail = catalog["availableModels"]
    model = _model_entry(avail, validate_model_override(mid, allowed_models=avail))
    provider, bare = model["id"].split("/", 1)
    config = {"provider": provider, "model": bare}
    effort = run.get("requestedEffort", model.get("defaultEffort"))
    if effort is not None:
        try:
            config["reasoningEffort"] = validate_effort_override(effort, supported_efforts=model["supportedEfforts"])
        except ValueError:
            raise ValueError("bad_model_override") from None
    return [{"id": "agent-default-model", "config": config}]


@contextmanager
def _zcode_attempt_directory(parent):
    directory = parent / ("teamup-effort-" + secrets.token_hex(16))
    marker = directory.with_suffix(".cleanup")
    directory.mkdir(mode=0o700)
    registered = False
    created_marker = False
    try:
        if os.name == "nt":
            cc_switch_engine._set_owner_only_dacl(directory, is_dir=True)
        with cc_switch_engine._pinned_open_dir(directory, expected_root=parent), marker.open("xb") as lock:
            created_marker = True
            if os.name == "nt":
                cc_switch_engine._set_owner_only_dacl(marker, is_dir=False)
            else:
                import fcntl
                os.chmod(marker, 0o600)
                fcntl.flock(lock, fcntl.LOCK_EX)
            ident = directory.stat()
            if not ident.st_ino:
                raise ValueError("unverified attempt directory")
            lock.write(f"{ident.st_dev}:{ident.st_ino}".encode("ascii"))
            lock.flush()
            os.fsync(lock.fileno())
            registered = True
            yield directory
    finally:
        if registered:
            _reclaim_zcode_attempt(marker)
        else:
            directory.rmdir()  # No credentials are written before the registration is durable.
            if created_marker:
                marker.unlink()


def _remove_zcode_directory(directory, identity):
    with cc_switch_engine._pinned_open_dir(directory, expected_root=directory.parent):
        info = directory.stat()
        if identity != f"{info.st_dev}:{info.st_ino}".encode("ascii"):
            raise ValueError("unverified cleanup directory")
        for child in directory.iterdir():
            info = child.lstat()
            if not stat.S_ISDIR(info.st_mode):
                child.unlink()
            else:
                # Remove only empty directories or junction entries. A populated
                # directory remains registered for inspection; never descend.
                child.rmdir()
    directory.rmdir()


def _reclaim_zcode_attempt(marker):
    """Remove only the registered physical directory. Keep the marker on sharing violations."""
    if not re.fullmatch(r"teamup-effort-[a-f0-9]{32}\.cleanup", marker.name):
        return
    directory = marker.with_suffix("")
    with cc_switch_engine._pinned_open_dir(marker.parent):
        if marker.stat().st_nlink != 1:
            raise ValueError("unverified cleanup registration")
        if os.name != "nt":
            import fcntl
            with marker.open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        # The pinned Win32 read shares read access only. An active attempt's
        # marker remains open for writing, so it cannot be reclaimed.
        identity = cc_switch_engine._pinned_read_bytes(marker, expected_root=marker.parent, max_bytes=120)
        if not re.fullmatch(rb"[0-9]+:[1-9][0-9]*", identity):
            raise ValueError("unverified cleanup registration")
        if os.path.lexists(directory):
            _remove_zcode_directory(directory, identity)
        marker.unlink()


def _recover_zcode_attempts(profile):
    parent = profile / ".zcode" / "v2"
    try:
        with cc_switch_engine._pinned_open_dir(parent, expected_root=profile):
            for marker in parent.glob("teamup-effort-*.cleanup"):
                try:
                    _reclaim_zcode_attempt(marker)
                except (OSError, ValueError):
                    continue  # Active, still locked, or no longer the registered physical directory.
    except (OSError, ValueError):
        return


@contextmanager
def _zcode_effort_config(profile, pin, run):
    source = profile / ".zcode" / "v2" / "provider_config.json"
    status = profile / "host-credentials-status.json"
    with cc_switch_engine._pinned_open_dir(source.parent, expected_root=profile):
        def read(path):
            if path.stat().st_nlink != 1:
                raise ValueError("bad_model_override")
            return json.loads(cc_switch_engine._pinned_read_bytes(path, expected_root=profile, max_bytes=2 * 1024 * 1024))

        data = read(source)
        selected = model_probe._verified_zcode_selection(model_probe._zcode_provider_selection(data), read(status), data=data)
        builtin = model_probe._zcode_pinned_builtin_rules(pin)
        if (not selected or selected[1] != run.get("requestedModel") or not builtin
                or run.get("zcodeSelectionDigest") != digest(data)):
            raise ValueError("bad_model_override")
        config = data["config"]
        entry = model_probe._zcode_reasoning_metadata(config, selected[0], selected[1], builtin)
        if entry.get("effortLocked", True):
            raise ValueError("bad_model_override")
        try:
            level = validate_effort_override(run.get("requestedEffort"), supported_efforts=entry["supportedEfforts"])
        except ValueError:
            raise ValueError("bad_model_override") from None
        default = config["defaultModelSelection"]
        options = default.setdefault("options", {})
        if not isinstance(options, dict):
            raise ValueError("bad_model_override")
        options["reasoningLevel"] = level
        if "reasoningLevel" in default:
            default["reasoningLevel"] = level
        # The vendor may normalize its JSON with atomic replacement and use
        # sibling lock files. Keep all of those writes local to this attempt.
        with _zcode_attempt_directory(source.parent) as attempt_dir:
            target = attempt_dir / source.name
            contents = json.dumps(data, ensure_ascii=True, allow_nan=False).encode("utf-8")
            cc_switch_engine._atomic_write_bytes(target, contents, expected_root=attempt_dir, owner_only_dacl=True)
            yield target


def _approved_antigravity_model_args(run):
    # run_job has already matched the held executable to the authenticated
    # lease identity. Validate the frozen pairing without probing again.
    model = validate_model_override(run["requestedModel"])
    effort = run.get("requestedEffort")
    identity = run.get("cliIdentity")
    if (not cli_identity_is_valid(identity) or run.get("approvedModelOverride") != {
            "model": model, "effort": effort, "cliIdentityDigest": identity["cliIdentityDigest"],
    }):
        raise ValueError("bad_model_override")
    args = ["--model", model]
    if "requestedEffort" in run:
        variant = model_probe.antigravity_variant_effort(model)
        if variant is not None:
            validate_effort_override(effort, supported_efforts=(variant,))
        else:
            args += ["--effort", validate_effort_override(effort, supported_efforts=REASONING_EFFORTS)]
    return args


def command(role, executable, workspace, run, *, dsh_patch=None, zcode_config=None):
    run_obj = run if isinstance(run, dict) else {}
    resume_sid = _valid_resume_session_id(role, run_obj)
    model_args = []
    if "requestedEffort" in run_obj and ("requestedModel" not in run_obj or role not in ROLE_EFFORT_OVERRIDES):
        raise ValueError("bad_model_override")
    if role == "dsh":
        if dsh_patch is None and "requestedModel" in run_obj:
            raise ValueError("bad_model_override")
        if dsh_patch is not None:
            model_args = ["--patch", str(dsh_patch)]
    elif role == "zcode":
        if "requestedModel" in run_obj and ("requestedEffort" not in run_obj or zcode_config is None):
            raise ValueError("bad_model_override")
    elif role == "antigravity" and "requestedModel" in run_obj:
        model_args = _approved_antigravity_model_args(run_obj)
    elif "requestedModel" in run_obj:
        flag = ROLE_CLI_FLAGS.get(role)
        if not flag:
            raise ValueError("bad_model_override")
        catalog = probe_host_models()["roles"].get(role, {})
        models = catalog.get("availableModels") or []
        model = validate_model_override(run_obj["requestedModel"], allowed_models=models)
        entry = _model_entry(models, model)
        model_args = [flag, entry.get("cliModelAlias", model) if role == "kimicode" else model]
        if "requestedEffort" in run_obj:
            try:
                effort = validate_effort_override(run_obj["requestedEffort"], supported_efforts=entry.get("supportedEfforts", ()))
            except ValueError:
                raise ValueError("bad_model_override") from None
            if role == "codex":
                model_args += ["-c", f"model_reasoning_effort={effort}"]
            elif role == "opencode":
                model_args[1] = f"{model}#{effort}"
            elif role == "kimicode":
                if catalog.get("stale") or not catalog.get("supportsEffortOverride") or entry.get("effortLocked"):
                    raise ValueError("bad_model_override")
    def _build_argv(prompt_text: str) -> list[str]:
        if role == "opencode":
            argv = [str(executable), "--standalone", "run", "--format", "json", *model_args]
            if resume_sid:
                argv.extend(["--session", resume_sid])
            argv.append(prompt_text)
            return argv
        if role == "codex":
            # MXC applies filesystem policy without refreshing the coordinator-owned DACL.
            config = ["-c", 'windows.sandbox="mxc"', "-c", 'approval_policy="never"', "-c", "notify=[]",
                      "-c", "sandbox_workspace_write.writable_roots=[]",
                      "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                      "-c", "sandbox_workspace_write.exclude_slash_tmp=true"]
            if resume_sid:
                return [str(executable), "exec", "resume", *model_args, "--json", "--skip-git-repo-check",
                        "-c", 'sandbox_mode="workspace-write"', *config, resume_sid, prompt_text]
            turns = run_obj.get("maxReworkTurns")
            persistent = type(turns) is int and turns > 1
            ephemeral = ["--ephemeral"] if run_obj.get("poolTakeRequest") and not persistent else []
            return [str(executable), "exec", *model_args, "--json", "-s", "workspace-write", "--skip-git-repo-check",
                    *ephemeral, *config, "-C", str(workspace), prompt_text]
        if role == "antigravity":
            argv = [str(executable), *model_args, "--print", prompt_text, "--mode", "auto", "--sandbox",
                    "--disable-slash-commands", "--output-format", "stream-json"]
            if resume_sid:
                argv.extend(["--conversation", resume_sid])
            argv.extend(["--add-dir", str(workspace)])
            return argv
        if role == "dsh":
            argv = [str(executable), "--expose-internals", str(_dsh_cli_js(Path(executable))),
                    "--profile", "headless", *model_args, "--json", "--permission-mode", "workspace-write",
                    "--approval-policy", "never", "--add-dir", str(workspace)]
            if resume_sid:
                argv.extend(["--session-id", resume_sid])
            argv.append(prompt_text)
            return argv
        if role == "zcode":
            argv = [str(executable), str(_zcode_cli_js(Path(executable))),
                    "-p", prompt_text, "--cwd", str(workspace), "--mode", "guarded",
                    "--output-format", "stream-json"]
            if resume_sid:
                argv.extend(["--resume", resume_sid])
            return argv
        argv = [str(executable), *model_args, "--prompt", prompt_text, "--output-format", "stream-json"]
        if resume_sid:
            argv.extend(["--session", resume_sid])
        argv.extend(["--add-dir", str(workspace)])
        return argv

    import subprocess as _subprocess

    if role == "opencode":
        base_prompt = _zero_context_handoff_prompt(run_obj)
        fb_header = " Rework Feedback: "
    else:
        payload = _stable_pinned_spec(run_obj)
        base_prompt = WORKER_STATIC_PREFIX + json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        fb_header = " [VERIFY_REWORK_FEEDBACK] "
    repo_map_text = _sanitize_cli_text(run_obj.get("repoMapSummary") or "")
    feedback_text = _sanitize_cli_text(run_obj.get("reworkFeedback") or "") if run_obj.get("reworkFeedback") else ""

    def _assemble(rmap: str, fb: str) -> list[str]:
        p = base_prompt
        if rmap:
            p += " " + rmap
        if fb:
            p += fb_header + fb
        return _build_argv(p)

    def _utf16_len(argv_list: list[str]) -> int:
        return len(_subprocess.list2cmdline(argv_list).encode("utf-16-le")) // 2

    argv = _assemble(repo_map_text, feedback_text)
    if _utf16_len(argv) > 30000 and repo_map_text:
        argv = _assemble("", feedback_text)
    if _utf16_len(argv) > 30000 and feedback_text:
        # Progressively shrink reworkFeedback to guarantee CreateProcessW stays strictly under 32,767 UTF-16 chars.
        lo, hi = 0, len(feedback_text)
        best = _assemble("", "")
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = _assemble("", feedback_text[:mid])
            if _utf16_len(cand) <= 30000:
                best = cand
                lo = mid + 1
            else:
                hi = mid - 1
        argv = best
    return argv


def _parse_jsonl_events(output: str) -> list[dict]:
    events: list[dict] = []
    for line in str(output or "").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def _antigravity_result_events(output):
    events = _parse_jsonl_events(output)
    if events:
        unwrapped = []
        for event in events:
            if event.get("event") == "result" and isinstance(event.get("result"), dict):
                unwrapped.append(event["result"])
            elif "status" in event and "conversation_id" in event:
                unwrapped.append(event)
        if unwrapped:
            return unwrapped
    try:
        obj = json.loads(output)
        if isinstance(obj, dict):
            if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
                return [obj["result"]]
            return [obj]
    except ValueError:
        pass
    return []


def session_id(role, output):
    if role == "antigravity":
        results = _antigravity_result_events(output)
        if not results:
            return None
        terminal = results[-1]
        if isinstance(terminal, dict) and terminal.get("status") == "SUCCESS":
            sid = terminal.get("conversation_id")
            if isinstance(sid, str) and sid.strip():
                return sid.strip()
        return None
    if role == "codex":
        events = _parse_jsonl_events(output)
        if not events:
            return None
        completed = any(
            event.get("type") in ("turn.completed", "final")
            or event.get("status") in ("completed", "SUCCESS")
            for event in events
        )
        if not completed:
            return None
        for event in reversed(events):
            for candidate in (
                event.get("thread_id"),
                event.get("session_id"),
                event.get("sessionId"),
                (event.get("thread") or {}).get("id") if isinstance(event.get("thread"), dict) else None,
            ):
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
        return None
    if role == "dsh":
        events = _parse_jsonl_events(output)
        if not events:
            return None
        final = events[-1]
        reason = final.get("reason")
        sid = final.get("sessionId")
        if (final.get("type") != "final" or not isinstance(reason, dict) or reason.get("kind") != "completed"
                or not isinstance(sid, str) or not sid.strip()):
            return None
        sid = sid.strip()
        session_events = [e.get("sessionId") for e in events if e.get("type") == "session"]
        if any(not isinstance(item, str) or item.strip() != sid for item in session_events):
            return None
        return sid
    if role == "opencode":
        events = _parse_jsonl_events(output)
        if not events:
            return None
        completed = any(
            event.get("type") in ("step_finish", "message.completed", "text", "session.idle")
            or event.get("role") == "assistant"
            or event.get("status") in ("completed", "SUCCESS")
            for event in events
        )
        if not completed:
            return None
        for event in reversed(events):
            for candidate in (
                event.get("sessionID"),
                event.get("session_id"),
                (event.get("properties") or {}).get("sessionID") if isinstance(event.get("properties"), dict) else None,
                (event.get("part") or {}).get("sessionID") if isinstance(event.get("part"), dict) else None,
            ):
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
        return None
    if role == "zcode":
        events = _parse_jsonl_events(output)
        if not events:
            return None
        terminal = events[-1]
        projection = terminal.get("projection")
        failed_states = ("failed", "error", "cancelled", "aborted", "interrupted")
        if (terminal.get("type") != "result" or terminal.get("is_error") or terminal.get("error")
                or terminal.get("status") in failed_states or not isinstance(projection, dict)
                or projection.get("status") in failed_states or not isinstance(terminal.get("response"), str)):
            return None
        sid = terminal.get("sessionId")
        return sid if isinstance(sid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid) else None
    events = _parse_jsonl_events(output)
    if (not events
            or events[-1].get("type") != "session.resume_hint"
            or not any(event.get("role") == "assistant" and not event.get("tool_calls") and event.get("content")
                       for event in events)):
        return None
    sid = events[-1].get("session_id")
    return sid.strip() if isinstance(sid, str) and sid.strip() else None


_TOOL_DENIED = re.compile(
    r"\bpermission\s+check\s+failed\b.{0,8192}?\buser\s+denied\s+permission\b"
    r"|\b(?:user\s+denied\s+permission|tool_permission_denied|user_denied_permission|approval request failed)\b"
    r"|\b(?:os error 5|access is denied|permissiondenied|eacces|eperm|read-only file system|unauthorizedaccessexception)\b",
    re.I | re.S,
)
_SANDBOX_FAILED = re.compile(
    r"(?:\b(?:setup refresh had errors|windows sandbox failed|sandbox_failed|helper_unknown_error|"
    r"blocked by sandbox|sandbox_violation|mxc(?:[ _-]policy)?[ _-](?:denied|blocked|failed)|"
    r"windows-acl\s+workspace\s+grant\s+failed|sandbox-local:\s*windows-acl|"
    r"status_dll_init_failed|0xc0000142|3221225794)\b|(?<![0-9])-1073741502\b|应用程序无法正常启动)",
    re.I,
)
_DSH_SANDBOX_ACL_RE = re.compile(
    r"\bwindows-acl\s+workspace\s+grant\s+failed\b",
    re.I,
)
_WAITING_BG_RE = re.compile(
    r"(?:\bwaiting\s+for\s+(?:\d+\s+)?background\s+task|\broot\s+agent\s+idle\b)",
    re.I,
)
_DLL_INIT_FAILED_CODES = frozenset((0xC0000142, -1073741502))
_CODEX_LIVE_SANDBOX_ABORT_HITS = 2
STALL_TIMEOUT_SECONDS = 300
NO_FS_CHANGE_TIMEOUT_SECONDS = 360


def _is_dll_init_exit(code):
    return type(code) is int and code in _DLL_INIT_FAILED_CODES


def _iter_nested_strings(value, depth=3):
    if isinstance(value, str):
        yield value
    elif depth > 0 and isinstance(value, list):
        for item in value:
            yield from _iter_nested_strings(item, depth - 1)
    elif depth > 0 and isinstance(value, dict):
        for key in ("code", "message", "reason", "detail", "details", "error", "data"):
            yield from _iter_nested_strings(value.get(key), depth - 1)


def _codex_sandbox_event_failed(event):
    """Inspect only structured host/sandbox errors (never assistant prose or normal test output)."""
    if not isinstance(event, dict):
        return False
    etype = event.get("type")
    if etype in ("error", "turn.failed", "run.failed", "tool.error", "tool_error"):
        return any(_SANDBOX_FAILED.search(text) for text in _iter_nested_strings(event))
    if etype == "item.completed":
        item = event.get("item")
        if (isinstance(item, dict)
                and item.get("type") in ("command_execution", "file_change", "apply_patch", "mcp_tool_call")):
            if _is_dll_init_exit(item.get("exit_code")):
                return True
            if item.get("status") in ("failed", "error", "denied", "rejected"):
                for key in ("error", "message", "code", "reason"):
                    if any(_SANDBOX_FAILED.search(text) for text in _iter_nested_strings(item.get(key))):
                        return True
    return False


def _dsh_sandbox_event_failed(event) -> bool:
    if not isinstance(event, dict):
        return False
    etype = str(event.get("type") or event.get("event") or "").lower()
    is_err = (
        event.get("is_error") is True
        or bool(event.get("error"))
        or etype in ("error", "tool_error", "tool.error")
        or str(event.get("status") or "").lower() in ("error", "failed", "failure", "denied")
    )
    if not is_err:
        return False
    for key in ("error", "errors", "message", "reason", "detail", "details", "output", "stderr", "content", "result"):
        if any(_DSH_SANDBOX_ACL_RE.search(text) for text in _iter_nested_strings(event.get(key))):
            return True
    return False


def _dsh_acl_failure(result):
    if _DSH_SANDBOX_ACL_RE.search(result.stderr.decode("utf-8", errors="replace")):
        return True
    return any(_dsh_sandbox_event_failed(event)
               for event in _parse_jsonl_events(result.stdout.decode("utf-8-sig", errors="replace")))


def _live_sandbox_watcher(role, abort_event, *, threshold=_CODEX_LIVE_SANDBOX_ABORT_HITS):
    """Abort a Codex or DSH headless run early if hard sandbox crashes repeat live."""
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    hits = 0

    def observe(stream, chunk):
        nonlocal hits
        if abort_event.is_set() or stream not in buffers or not chunk:
            return
        buf = buffers[stream]
        buf.extend(chunk)
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                if len(buf) > 131072:
                    del buf[:len(buf) - 131072]
                break
            raw_line = bytes(buf[:nl])
            del buf[:nl + 1]
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            matched = False
            if role == "dsh":
                if stream == "stderr":
                    matched = _DSH_SANDBOX_ACL_RE.search(text) is not None
                elif text.startswith("{"):
                    try:
                        event = json.loads(text)
                    except (ValueError, RecursionError):
                        event = None
                    matched = _dsh_sandbox_event_failed(event)
            elif stream == "stderr":
                matched = _SANDBOX_FAILED.search(text) is not None
            elif text.startswith("{"):
                try:
                    event = json.loads(text)
                except (ValueError, RecursionError):
                    event = None
                matched = _codex_sandbox_event_failed(event)
            if matched:
                hits += 1
                if hits >= threshold:
                    abort_event.set()
                    return

    return observe


def _codex_sandbox_watcher(abort_event, *, threshold=_CODEX_LIVE_SANDBOX_ABORT_HITS):
    """Backwards-compatible Codex live sandbox abort watcher."""
    return _live_sandbox_watcher("codex", abort_event, threshold=threshold)


def _worker_diagnostic(result):
    """Read host errors across adapters without inspecting successful assistant output."""
    def messages(value, depth=3):
        if isinstance(value, str):
            yield value
        elif depth and isinstance(value, list):
            for item in value:
                yield from messages(item, depth - 1)
        elif depth and isinstance(value, dict):
            for key in ("code", "message", "reason", "detail", "details", "error", "data"):
                yield from messages(value.get(key), depth - 1)

    def diagnostic_messages():
        yield result.stderr.decode("utf-8-sig", errors="replace")
        output = result.stdout.decode("utf-8-sig", errors="replace")
        events = _parse_jsonl_events(output)
        if not events:
            try:
                events = [json.loads(output)]
            except (ValueError, RecursionError):
                if result.exit_code and not output.lstrip().startswith(("{", "[")):
                    yield output
                return
        for event in events:
            if not isinstance(event, dict):
                continue
            for key in ("error", "errors", "errorMessage", "diagnostic", "diagnostics"):
                yield from messages(event.get(key))
            if event.get("type") in ("error", "turn.failed", "run.failed", "tool.error", "tool_error"):
                yield from messages(event)
            elif event.get("type") == "tool_result" and (event.get("is_error") or event.get("error")):
                yield from messages(event)
                for key in ("content", "output", "stderr", "result"):
                    yield from messages(event.get(key))
            elif event.get("type") == "item.completed":
                item = event.get("item")
                if (isinstance(item, dict)
                        and item.get("type") in ("command_execution", "file_change", "apply_patch", "mcp_tool_call")
                        and (item.get("exit_code") or item.get("status") in ("failed", "error", "denied", "rejected"))):
                    if _is_dll_init_exit(item.get("exit_code")):
                        yield "0xc0000142"
                    yield from messages(item)
                    for key in ("aggregated_output", "output", "stderr", "result"):
                        yield from messages(item.get(key))
            elif event.get("type") == "tool_use":
                part = event.get("part")
                state = part.get("state") if isinstance(part, dict) else None
                if isinstance(state, dict) and state.get("status") == "error":
                    yield from messages(state.get("error"))
            elif event.get("event") == "step_update" and isinstance(event.get("step_update"), dict):
                step = event["step_update"]
                if step.get("state") in ("ERROR", "FAILED"):
                    tinfo = step.get("tool_info")
                    if isinstance(tinfo, dict):
                        yield from messages(tinfo.get("error"))
                    yield from messages(step)
            elif event.get("event") == "result" and isinstance(event.get("result"), dict):
                res_obj = event["result"]
                if res_obj.get("denied_actions"):
                    yield "tool_permission_denied"
                if str(res_obj.get("status", "")).lower() in ("error", "failed", "failure", "denied", "rejected"):
                    yield from messages(res_obj)
                for key in ("error", "errors", "errorMessage", "diagnostic", "diagnostics"):
                    yield from messages(res_obj.get(key))
            elif (str(event.get("status", "")).lower() in ("error", "failed", "failure", "denied", "rejected")
                  or result.exit_code and not event.get("type")
                  and str(event.get("status", "")).lower() not in ("ok", "success", "completed")):
                yield from messages(event)

    if _is_dll_init_exit(getattr(result, "exit_code", None)):
        return "sandbox_failed"
    denied = False
    for message in diagnostic_messages():
        if _SANDBOX_FAILED.search(message):
            return "sandbox_failed"
        denied = denied or _TOOL_DENIED.search(message) is not None
    return "tool_permission_denied" if denied else None


def _worker_outcome(role, result):
    if result.status != "exited":
        reason = {"timeout": "timed_out", "stalled": "stalled", "cancelled": "cancelled",
                  "zero_progress_stalled": "zero_progress_stalled", "output_limit": "output_limit"}[result.status]
        return reason, reason, None
    if result.exit_code:
        return "cli_failed", _worker_diagnostic(result) or "cli_exit", None
    try:
        sid = session_id(role, result.stdout.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        sid = None
    if isinstance(sid, str) and 0 < len(sid) <= 256:
        return "completed", "completed", sid
    return "cli_failed", _worker_diagnostic(result) or "output_parse", None


import unicodedata


_LOCAL_PATH_SCRUB_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:[a-z]:[\\/]|\\\\)(?:[^\s\"'<>|`]+(?:\s+[^\s\"'<>|`]+(?=[\\/]|(?:\.[a-z0-9]{1,8}\b)))*)"
)


def _strip_unicode_controls(text: str) -> str:
    return "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in text)


def _truncate_idempotent_summary(text: str, max_chars: int) -> str:
    """Truncate text to <= max_chars without slicing mid-[SECRET_REDACTED] or breaking redaction idempotency."""
    if not text:
        return ""
    if len(text) <= max_chars:
        return text if redact_secrets_only(text) == text else ""
    limit = max(1, max_chars - 1)
    cut = text[:limit]
    # Avoid slicing mid-[SECRET_REDACTED] or [本机路径] placeholder
    open_br = cut.rfind("[")
    close_br = cut.rfind("]")
    if open_br > close_br:
        cut = cut[:open_br]
    cut = cut.rstrip()
    if not cut:
        return ""
    candidate = cut + "…"
    # If truncation created a partial sensitive token that redact_secrets_only would re-expand, trim back by token.
    while candidate and redact_secrets_only(candidate) != candidate:
        cut = re.sub(r"\s*\S+$", "", cut).rstrip()
        if not cut:
            return ""
        candidate = cut + "…"
    return candidate if len(candidate) <= max_chars and redact_secrets_only(candidate) == candidate else ""


def _clean_natural_summary(raw_text: str, *, max_chars: int = 220) -> str:
    """Clean and redact a CLI's natural final assistant output into a concise 1-2 line summary."""
    text = str(raw_text or "")
    if not text.strip():
        return ""
    # 1. Strip fenced code blocks, markdown formatting, and Unicode control/format chars FIRST
    # so markdown splitters (e.g. sk-**proj**-) or zero-width chars cannot hide secrets from redaction.
    text = re.sub(r"```[\s\S]*?```", " ", text)
    lines = []
    for raw_line in text.splitlines():
        line = _strip_unicode_controls(raw_line).strip()
        line = re.sub(r"^(?:#{1,6}\s+|[-*•]\s+|\d+\.\s+)", "", line).strip()
        line = line.replace("`", "").replace("**", "")
        if line:
            lines.append(line)
    compact = re.sub(r"\s+", " ", " ".join(lines)).strip()
    if not compact:
        return ""
    # 2. Redact secrets and scrub local Windows/UNC paths BEFORE truncation.
    compact = redact_secrets_only(compact)
    compact = _LOCAL_PATH_SCRUB_RE.sub("[本机路径]", compact)
    compact = re.sub(r"\s+", " ", compact).strip()
    # 3. Idempotent truncation guaranteed to pass coordinator _result_valid.
    return _truncate_idempotent_summary(compact, max_chars)


def _extract_content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in (None, "text", "output_text"):
                val = item.get("text") or item.get("content")
                if isinstance(val, str) and val.strip():
                    parts.append(val)
        return "\n".join(parts)
    return ""


def _extract_natural_summary(role: str, stdout: bytes) -> str:
    """Extract the final natural assistant summary from native CLI stdout without changing prompts."""
    if not stdout:
        return ""
    output = stdout.decode("utf-8-sig", errors="replace")
    candidate = ""
    if role == "antigravity":
        for event in reversed(_antigravity_result_events(output)):
            for key in ("response", "result", "text", "message"):
                val = _extract_content_text(event.get(key))
                if val.strip():
                    candidate = val
                    break
            if candidate:
                break
        if not candidate:
            deltas = []
            for ev in _parse_jsonl_events(output):
                step = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else None
                if step and isinstance(step.get("text_delta"), str):
                    deltas.append(step["text_delta"])
            candidate = "".join(deltas)
    else:
        events = _parse_jsonl_events(output)
        if role == "codex":
            for ev in reversed(events):
                item = ev.get("item") if isinstance(ev.get("item"), dict) else None
                if item and item.get("type") in ("agent_message", "message"):
                    val = _extract_content_text(item.get("text") or item.get("content"))
                    if val.strip():
                        candidate = val
                        break
                if ev.get("role") == "assistant":
                    val = _extract_content_text(ev.get("content") or ev.get("text"))
                    if val.strip():
                        candidate = val
                        break
        elif role == "dsh":
            for ev in reversed(events):
                if ev.get("type") in ("final", "result", "assistant"):
                    msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                    for raw_val in (ev.get("result"), ev.get("response"), ev.get("text"),
                                    ev.get("content"), msg.get("content")):
                        val = _extract_content_text(raw_val)
                        if val.strip():
                            candidate = val
                            break
                    if candidate:
                        break
        elif role == "opencode":
            text_chunks = []
            for ev in events:
                part = ev.get("part") if isinstance(ev.get("part"), dict) else None
                if ev.get("type") == "text" and part and isinstance(part.get("text"), str):
                    text_chunks.append(part["text"])
                elif ev.get("role") == "assistant":
                    val = _extract_content_text(ev.get("content") or ev.get("text"))
                    if val.strip():
                        text_chunks = [val]
            if text_chunks:
                candidate = "\n".join(text_chunks[-3:])
        elif role == "zcode":
            for ev in reversed(events):
                if ev.get("type") in ("result", "final", "assistant"):
                    for raw_val in (ev.get("response"), ev.get("result"), ev.get("text"), ev.get("content")):
                        val = _extract_content_text(raw_val)
                        if val.strip():
                            candidate = val
                            break
                    if candidate:
                        break
        else:  # kimicode and fallback JSONL
            for ev in reversed(events):
                if ev.get("role") == "assistant" and not ev.get("tool_calls"):
                    val = _extract_content_text(ev.get("content") or ev.get("text"))
                    if val.strip():
                        candidate = val
                        break
    return _clean_natural_summary(candidate, max_chars=220)


def _actual_model(role, stdout, native_id):
    """Read only protocol metadata. Assistant text, CLI arguments and defaults are not receipts."""
    output = stdout.decode("utf-8-sig", errors="replace")
    if role == "antigravity":
        events = _antigravity_result_events(output)
        if not events:
            return None
    else:
        events = _parse_jsonl_events(output)
    for event in reversed(events):
        if not isinstance(event, dict):
            continue
        event_session = (event.get("sessionId") or event.get("session_id") or event.get("sessionID")
                         or event.get("conversation_id") or event.get("thread_id"))
        if event_session and event_session != native_id:
            continue
        provider = None
        if role == "opencode" and event.get("type") == "message.updated":
            props = event.get("properties")
            info = props.get("info") if isinstance(props, dict) else None
            if not isinstance(info, dict) or info.get("role") != "assistant":
                continue
            if info.get("sessionID") != native_id:
                continue
            provider, model = info.get("providerID"), info.get("modelID")
            if not isinstance(provider, str) or not isinstance(model, str):
                continue
        elif ((role == "codex" and event.get("type") == "turn.completed")
              or (role == "dsh" and event.get("type") == "final")
              or (role == "zcode" and event.get("type") in ("result", "final", "assistant"))
              or (role == "antigravity" and event.get("status") == "SUCCESS")
              or (role == "kimicode" and event.get("role") == "assistant")):
            model = event.get("actualModel") or event.get("model")
            provider = event.get("providerID") or event.get("provider_id")
        else:
            continue
        if model is not None:
            try:
                model = validate_model_override(model)
                if provider:
                    provider = validate_model_override(provider)
                    if "/" in provider or ("/" in model and not model.startswith(provider + "/")):
                        return None
                    if "/" not in model:
                        model = validate_model_override(provider + "/" + model)
                return model if redact_secrets_only(model) == model else None
            except ValueError:
                return None
    return None


def _emit_desktop_event(on_event, *, task_id: str, role: str, kind: str, text: str, meta: dict | None = None) -> None:
    if not callable(on_event):
        return
    try:
        on_event({
            "taskId": str(task_id or ""),
            "senderRole": str(role or ""),
            "kind": str(kind or "worker_progress"),
            "text": str(text or ""),
            "meta": dict(meta or {}),
        })
    except Exception:
        pass


def _verify_pinned_cli_binary(role: str, pin: dict, *, allow_opt_in: bool = False) -> Path:
    """Validate pinned CLI binary existence, non-reparse physical identity, and exact SHA-256."""
    if not isinstance(pin, dict) or not isinstance(pin.get("path"), str) or not isinstance(pin.get("sha256"), str):
        raise ValueError("desktop CLI pin does not match")
    cli = Path(pin["path"])
    if role == "dsh":
        cli_dir = directory_physical_identity(str(cli.parent))
        res_dir = cli.parent / "resources"
        res_id = directory_physical_identity(str(res_dir))
        asar = res_dir / "app.asar"
        expected_asar_sha = str(pin.get("asarSha256") or "")
        if (not cli.is_absolute() or cli.name.casefold() != "deepseek harness.exe"
                or not cli_dir.get("ok") or cli_dir.get("hasReparseAncestor")
                or not res_id.get("ok") or res_id.get("hasReparseAncestor")
                or Path(res_id["realPath"]) != res_dir
                or cli.resolve(strict=True) != cli or not cli.is_file()
                or not asar.is_file() or asar.resolve(strict=True) != asar
                or not HEX.fullmatch(expected_asar_sha)
                or _file_sha256(cli) != pin["sha256"]
                or _file_sha256(asar) != expected_asar_sha):
            raise ValueError("desktop CLI pin does not match")
        return cli

    if role == "codex":
        if not allow_opt_in or not cli.is_absolute():
            raise ValueError("desktop CLI pin does not match")
        winapps_root = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
        winapps_re = re.compile(
            r"^" + re.escape(winapps_root.as_posix()) + r"/OpenAI\.Codex_[A-Za-z0-9._+-]+/app/resources/codex\.exe$",
            re.IGNORECASE,
        )
        if not winapps_re.fullmatch(cli.as_posix()):
            raise ValueError("desktop CLI pin does not match")
        real_cli = cli.resolve(strict=True)
        if cli != real_cli or not winapps_re.fullmatch(real_cli.as_posix()):
            raise ValueError("desktop CLI pin does not match")
        real_parent_id = directory_physical_identity(str(real_cli.parent))
        if (not real_parent_id.get("ok") or real_parent_id.get("hasReparseAncestor")
                or Path(real_parent_id["realPath"]) != cli.parent or not real_cli.is_file() or _file_sha256(real_cli) != pin["sha256"]):
            raise ValueError("desktop CLI pin does not match")
        return real_cli

    if role == "zcode":
        if not allow_opt_in or not cli.is_absolute():
            raise ValueError("desktop CLI pin does not match")
        if cli.name.casefold() != "zcode.exe" or cli != _zcode_expected_exe():
            raise ValueError("desktop CLI pin does not match")
        for key, path in (("providerSha256", _zcode_provider_file(cli)),
                          ("entrySha256", _zcode_cli_js(cli)), ("sha256", cli)):
            expected = pin.get(key)
            identity = directory_physical_identity(str(path))
            if (not isinstance(expected, str) or not HEX.fullmatch(expected)
                    or not path.is_file() or identity.get("hasReparseAncestor")
                    or Path(identity.get("realPath", "")) != path
                    or _file_sha256(path) != expected):
                raise ValueError(f"Z-Code {key} pin does not match")
        return cli

    if role == "opencode":
        if not allow_opt_in:
            raise ValueError("desktop CLI pin does not match")
        home = Path.home()
        allowed_opencode = {home / rel for rel in OPT_IN_ALT_PATHS["opencode"]}
        parent_id = directory_physical_identity(str(cli.parent))
        if (cli not in allowed_opencode or cli.resolve(strict=True) != cli
                or not parent_id.get("ok") or parent_id.get("hasReparseAncestor")
                or not cli.is_file() or _file_sha256(cli) != pin["sha256"]):
            raise ValueError("desktop CLI pin does not match")
        return cli

    if role not in CLI_PATHS:
        raise ValueError("unsupported headless role")
    cc_switch_engine._assert_no_reparse_ancestors(cli)
    parent_id = directory_physical_identity(str(cli.parent))
    if (cli != Path.home() / CLI_PATHS[role] or cli.resolve(strict=True) != cli
            or not parent_id.get("ok") or parent_id.get("hasReparseAncestor")
            or not cli.is_file()
            or _file_sha256(cli) != pin["sha256"]):
        raise ValueError("desktop CLI pin does not match")
    return cli


def _cli_health_file_path(deployment_id: str) -> Path:
    safe_dep = re.sub(r"[^A-Za-z0-9._-]", "_", str(deployment_id or "local").strip() or "local")
    return Path(tempfile.gettempdir()) / "teamup-workbench" / f"cli-health-{safe_dep}.json"


class _LiveProgressTracker:
    """Thread-safe bounded progress observer for a single headless worker execution."""

    def __init__(self, *, started_at_ms: int | None = None, role: str = ""):
        self._lock = threading.Lock()
        self._role = str(role or "")
        self._started_at_ms = started_at_ms if started_at_ms is not None else int(time.time() * 1000)
        self._last_activity_at = self._started_at_ms
        self._prior_cpu_seconds = 0.0
        self._turn_cpu_seconds = 0.0
        self._prior_fs_changes = 0
        self._turn_fs_changes = 0
        self._output_bytes = 0
        self._last_tool = ""
        self._tail: list[str] = []
        self._waiting_bg = False
        self._zero_progress_warning = False
        self._buffers = {"stdout": bytearray(), "stderr": bytearray()}

    def begin_turn(self) -> None:
        with self._lock:
            self._prior_cpu_seconds += self._turn_cpu_seconds
            self._turn_cpu_seconds = 0.0
            self._prior_fs_changes += self._turn_fs_changes
            self._turn_fs_changes = 0
            self._waiting_bg = False
            self._zero_progress_warning = False
            self._buffers["stdout"].clear()
            self._buffers["stderr"].clear()

    def is_waiting_background(self) -> bool:
        with self._lock:
            return self._waiting_bg

    def _extract_tool_and_line(self, stream: str, text: str) -> tuple[str, str]:
        if stream == "stdout" and text.startswith("{"):
            try:
                ev = json.loads(text)
            except (ValueError, RecursionError):
                ev = None
            if isinstance(ev, dict):
                step = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else None
                if step and step.get("step_type") == "tool" and step.get("tool_name"):
                    tname = str(step.get("tool_name") or "")
                    params = (step.get("tool_info") or {}).get("parameters") if isinstance(step.get("tool_info"), dict) else {}
                    hint = ""
                    if isinstance(params, dict):
                        hint = str(params.get("CommandLine") or params.get("Path") or "")
                    label = f"{tname}: {hint}".strip(": ") if hint else tname
                    return label, f"[tool] {label}"
                item = ev.get("item") if isinstance(ev.get("item"), dict) else None
                if item and item.get("type") == "command_execution":
                    cmd = str(item.get("command") or "")
                    return f"cmd: {cmd}", f"[cmd] {cmd}"
                if ev.get("type") in ("tool_use", "tool_call") and ev.get("name"):
                    return str(ev.get("name")), f"[tool] {ev.get('name')}"
                part = ev.get("part") if isinstance(ev.get("part"), dict) else None
                if part and part.get("type") == "tool" and part.get("tool"):
                    return str(part.get("tool")), f"[tool] {part.get('tool')}"
                if step and step.get("text_delta"):
                    return "", str(step.get("text_delta"))
        return "", text

    def observe_output(self, stream: str, chunk: bytes) -> None:
        if stream not in self._buffers or not chunk:
            return
        now_ms = int(time.time() * 1000)
        with self._lock:
            self._output_bytes += len(chunk)
            self._last_activity_at = now_ms
            buf = self._buffers[stream]
            buf.extend(chunk)
            while True:
                nl = buf.find(b"\n")
                if nl < 0:
                    if len(buf) > 65536:
                        del buf[:len(buf) - 65536]
                    break
                raw = bytes(buf[:nl])
                del buf[:nl + 1]
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                tool, line = self._extract_tool_and_line(stream, text)
                clean = redact_secrets_only(_sanitize_cli_text(line))[:160]
                if self._role in ("", "antigravity"):
                    is_status_only_json = False
                    if not tool and stream == "stdout" and text.startswith("{"):
                        try:
                            ev = json.loads(text)
                        except (ValueError, RecursionError):
                            ev = None
                        if isinstance(ev, dict):
                            ev_kind = str(ev.get("event") or ev.get("type") or "").lower()
                            if ev_kind in ("heartbeat", "ping", "keepalive", "status"):
                                is_status_only_json = True
                            elif ev_kind == "step_update" and isinstance(ev.get("step_update"), dict):
                                step_u = ev["step_update"]
                                if not step_u.get("text_delta") and not step_u.get("tool_name"):
                                    is_status_only_json = True
                    if not tool and clean and _WAITING_BG_RE.search(clean):
                        self._waiting_bg = True
                    elif tool or (clean and not is_status_only_json):
                        self._waiting_bg = False
                if tool:
                    self._last_tool = redact_secrets_only(_sanitize_cli_text(tool))[:120]
                if clean:
                    self._tail.append(clean)
                    if len(self._tail) > 10:
                        del self._tail[:-10]

    def observe_progress(self, stats: dict) -> None:
        if not isinstance(stats, dict):
            return
        with self._lock:
            if "cpuSeconds" in stats:
                self._turn_cpu_seconds = max(self._turn_cpu_seconds, float(stats["cpuSeconds"]))
            if "outputBytes" in stats:
                self._output_bytes = max(self._output_bytes, int(stats["outputBytes"]))
            if "fsChanges" in stats:
                fs_now = int(stats["fsChanges"])
                if fs_now > self._turn_fs_changes:
                    self._last_activity_at = int(time.time() * 1000)
                    self._waiting_bg = False
                    self._zero_progress_warning = False
                self._turn_fs_changes = max(self._turn_fs_changes, fs_now)
            if "zeroProgressWarning" in stats:
                self._zero_progress_warning = bool(stats["zeroProgressWarning"])

    def snapshot(self) -> dict:
        with self._lock:
            elapsed = max(0.0, round((int(time.time() * 1000) - self._started_at_ms) / 1000.0, 1))
            out = {
                "elapsedSec": round(elapsed, 2),
                "cpuSeconds": round(self._prior_cpu_seconds + self._turn_cpu_seconds, 2),
                "outputBytes": int(self._output_bytes),
                "fsChanges": int(self._prior_fs_changes + self._turn_fs_changes),
                "lastActivityAt": int(self._last_activity_at),
                "tailLines": list(self._tail[-10:]),
            }
            if self._last_tool:
                out["lastTool"] = self._last_tool
            if self._zero_progress_warning:
                out["zeroProgressWarning"] = True
            return out


_CODEX_SANDBOX_CACHE: dict[tuple[str, str], tuple[float, bool]] = {}
_CODEX_SANDBOX_CACHE_TTL_SECONDS = 300.0


def _probe_codex_mxc_sandbox(cli_path: Path, *, cache_key: tuple[str, str] | None = None) -> bool:
    """Zero-token preflight verifying Codex MXC can launch Windows PowerShell without 0xC0000142."""
    if os.name != "nt":
        return True
    now = time.monotonic()
    if cache_key is not None:
        cached = _CODEX_SANDBOX_CACHE.get(cache_key)
        if cached and now - cached[0] < _CODEX_SANDBOX_CACHE_TTL_SECONDS:
            return cached[1]
    ps_exe = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not ps_exe.is_file():
        return True
    tmp_dir = Path(tempfile.mkdtemp(prefix="teamup-codex-mxc-probe-"))
    ok = False
    try:
        argv = [
            str(cli_path), "sandbox",
            "-c", 'windows.sandbox="mxc"',
            "-c", 'sandbox_mode="workspace-write"',
            "--", str(ps_exe), "-NoProfile", "-Command", "Write-Output TEAMUP_MXC_OK",
        ]
        # MXC PowerShell requires the session default desktop on affected Windows builds.
        res = run_headless_process(argv, tmp_dir, timeout=8.0, output_limit=65536,
                                   use_default_desktop=True)
        ok = (
            res.status == "exited"
            and res.exit_code == 0
            and b"TEAMUP_MXC_OK" in res.stdout
        )
    except OSError:
        ok = False
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    if cache_key is not None:
        _CODEX_SANDBOX_CACHE[cache_key] = (now, ok)
    return ok


_ALLOWED_CLI_ERROR_CODES = frozenset({
    "binary_missing",
    "pin_mismatch",
    "asar_pin_mismatch",
    "cli_untrusted_path",
    "cli_permission_denied",
    "cli_probe_error",
    "signature_invalid",
    "cli_incompatible_flags",
    "repin_required",
    "sandbox_unhealthy",
})


def _classify_cli_probe_error(exc: BaseException) -> str:
    """Map binary verification failures to fixed error codes without leaking paths or secrets."""
    msg = (str(exc) or "").lower()
    if msg == "publisher_mismatch":
        return "signature_invalid"
    if "sandbox_unhealthy" in msg:
        return "sandbox_unhealthy"
    if msg in _ALLOWED_CLI_ERROR_CODES:
        return msg
    if isinstance(exc, FileNotFoundError) or any(tok in msg for tok in ("missing", "not found", "does not exist")):
        return "binary_missing"
    if "asar" in msg:
        return "asar_pin_mismatch"
    if any(tok in msg for tok in ("sha256", "checksum", "hash", "digest", "pin")):
        return "pin_mismatch"
    if isinstance(exc, PermissionError):
        return "cli_permission_denied"
    if any(tok in msg for tok in ("windowsapps", "reparse", "outside", "untrusted", "symlink", "junction", "path", "executable", "suffix")):
        return "cli_untrusted_path"
    return "cli_probe_error"


def _execution_identity(role, held, repin_generation=0):
    if repin_generation and held["trust_mode"] == "pinned_sha256":
        held = {**held, "trust_mode": "re_pinned_high_il"}
    version = cli_version_label(verified_cli_version(role, held))
    dependencies = {key: value["sha256"] for key, value in held["dependencies"].items()}
    identity = {
        "cliVersion": version, "cliSha256": held["sha256"], "trustMode": held["trust_mode"],
        "cliIdentityDigest": digest({"role": role, "sha256": held["sha256"], "version": version,
                                     "trustMode": held["trust_mode"], "dependencies": dependencies}),
    }
    if not cli_identity_is_valid(identity):
        raise ValueError("cli_incompatible_flags")
    return identity


def _cli_file_state(paths):
    values = []
    for path in paths:
        try:
            metadata = os.stat(path, follow_symlinks=False)
            values.append((metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns,
                           metadata.st_ctime_ns, metadata.st_nlink))
        except OSError:
            values.append(None)
    return tuple(values)


def probe_configured_clis(
    config: dict,
    *,
    deployment_id: str = "",
    health_path: Path | None = None,
    observations: dict | None = None,
    public_dir: Path | None = None,
    repin_generations: dict | None = None,
) -> dict:
    """Zero-token read-only probe of all configured CLI pins, writing an atomic redacted health summary."""
    cli_map = config.get("cli") if isinstance(config, dict) and isinstance(config.get("cli"), dict) else {}
    roles_out: dict[str, dict] = {}
    for role in SUPPORTED_CLI_ROLES:
        pin = cli_map.get(role)
        if not isinstance(pin, dict):
            continue
        allow_opt = role in ("opencode", "codex", "zcode")
        identity = None
        err_code = ""
        try:
            proof = {"public_dir": public_dir} if role == "codex" and public_dir else {}
            with verified_cli(role, pin, allow_opt_in=allow_opt, **proof) as held:
                identity = _execution_identity(role, held, (repin_generations or {}).get(role, 0))
                if role == "codex" and public_dir is not None:
                    if not _probe_codex_mxc_sandbox(
                        held["path"], cache_key=(identity["cliSha256"], identity["cliVersion"])
                    ):
                        raise ValueError("sandbox_unhealthy")
                if observations is not None:
                    paths = (held["path"], *(item["path"] for item in held["dependencies"].values()))
                    observations[role] = (identity, paths, _cli_file_state(paths))
        except Exception as exc:
            identity = None
            err_code = (_classify_cli_probe_error(exc) if isinstance(exc, (OSError, ValueError, TypeError))
                        else "cli_probe_error")
            if observations is not None:
                observations.pop(role, None)
        pinned = bool(identity and identity["trustMode"] == "pinned_sha256")
        roles_out[role] = {
            "configured": True,
            "pinVerified": pinned,
            "status": "ready" if identity else ("needs_review" if err_code == "repin_required" else "unavailable"),
            "availability": ("pin_verified_on_demand" if pinned else "trusted_on_demand") if identity else "unavailable",
            **({"trustMode": identity["trustMode"]} if identity else {}),
            "mode": "headless_cli_on_demand",
            "cacheStrategy": "task_scoped_session_reuse" if role in _SESSION_REUSE_ROLES else "static_prefix",
            "version": identity["cliVersion"] if identity else "",
            "pinnedVersion": cli_version_label(pin.get("version")),
            **({"errorCode": err_code} if err_code in _ALLOWED_CLI_ERROR_CODES else {}),
        }
    report = {
        "schema": "teamup.cli_health.v1",
        "deploymentId": str(deployment_id or ""),
        "checkedAt": time.time(),
        "cliCount": len(roles_out),
        "verifiedCount": sum(1 for item in roles_out.values() if item["status"] == "ready"),
        "roles": roles_out,
    }
    target = health_path if health_path is not None else _cli_health_file_path(deployment_id)
    tmp_name = None
    try:
        cc_switch_engine._assert_no_reparse_ancestors(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".cli-health-", suffix=".tmp", dir=str(target.parent))
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(report, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        os.replace(tmp_name, target)
    except (OSError, ValueError):
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return report


def run_job(role, pin, root, run, stop, on_event=None, *, allow_opt_in: bool = False, session_cache=None,
            enrollment_pin=None, repin_generation=0, progress_tracker: _LiveProgressTracker | None = None,
            advisor_pins=None):
    cli_elapsed = 0.0
    stdout, stderr, code, native_id = b"", b"", 0, None
    reason, win_error = "worktree_identity", None
    verify_extra: dict[str, object] = {}
    verify_failure = None
    salvaged_session_override = False
    patch_dir = None
    run_resources = ExitStack()
    receipt_identity = {}
    zcode_config = None
    dsh_patch = None
    dsh_selection_digest = None
    task_id = str((run or {}).get("taskId") or "") if isinstance(run, dict) else ""
    active_paths = {**CLI_PATHS, **OPT_IN_CLI_PATHS} if allow_opt_in else CLI_PATHS
    active_roles = set(SUPPORTED_CLI_ROLES) if allow_opt_in else (set(ROLES) | set(OPTIONAL_ROLES) - {"opencode", "codex"})
    effective_run = dict(run) if isinstance(run, dict) else run
    used_cached_session = False
    cached_ratio = 0.0
    if isinstance(effective_run, dict):
        for field in ("resumeSessionId", "resumeTaskId", "resumeWorkspace", "resumeTurns"):
            effective_run.pop(field, None)
        cached = session_cache.pop(role, None) if isinstance(session_cache, dict) else None
        if (task_id and isinstance(cached, dict) and cached.get("taskId") == task_id
                and cached.get("requestedModel") == effective_run.get("requestedModel")
                and cached.get("requestedEffort") == effective_run.get("requestedEffort")
                and cached.get("cliIdentity") == effective_run.get("cliIdentity")
                and (role != "zcode" or cached.get("zcodeSelectionDigest") == effective_run.get("zcodeSelectionDigest"))
                and cached.get("workspaceIdentity") == effective_run.get("workspaceIdentity")
                and type(cached.get("contextRatio")) in (int, float)
                and 0 <= cached["contextRatio"] < SESSION_REUSE_CONTEXT_CAP):
            candidate = dict(effective_run, resumeSessionId=cached.get("sessionId"),
                             resumeTaskId=task_id, resumeWorkspace=cached.get("workspace"),
                             resumeTurns=cached.get("turns"))
            if _valid_resume_session_id(role, candidate):
                effective_run = candidate
                used_cached_session = True
                cached_ratio = cached["contextRatio"]
    try:
        if role not in active_roles or (role not in ("dsh", "codex", "zcode") and role not in active_paths):
            raise ValueError("unsupported headless role")
        workspace = Path(effective_run["workspace"])
        if (workspace.parent != root / "attempts" or not re.fullmatch(r"[a-f0-9]{32}", workspace.name)
                or not HEX.fullmatch(effective_run["id"])):
            raise ValueError("worktree is outside the registered parent")
        parent = directory_physical_identity(str(workspace.parent))
        identity = directory_physical_identity(str(workspace))
        if (not parent.get("ok") or parent.get("hasReparseAncestor")
                or Path(parent["realPath"]) != workspace.parent
                or not identity.get("ok") or identity.get("hasReparseAncestor")
                or Path(identity["realPath"]) != workspace
                or not workspace.is_dir()
                or effective_run["workspaceIdentity"] != [str(identity["dev"]), str(identity["ino"])]):
            raise ValueError("worktree identity unavailable")
        reason = "cli_pin"
        if role == "zcode" and effective_run.get("cliPinDigest") != digest(enrollment_pin or pin):
            raise ValueError("Z-Code CLI pin does not match the approved lease")
        proof = {"public_dir": root / "public"} if role == "codex" else {}
        held = run_resources.enter_context(verified_cli(role, pin, allow_opt_in=allow_opt_in, **proof))
        observed = _execution_identity(role, held, repin_generation)
        if "cliIdentity" in effective_run:
            if observed != effective_run["cliIdentity"]:
                raise ValueError("cli_identity_mismatch")
            receipt_identity = {"cliIdentity": observed}
        elif observed["trustMode"] != "pinned_sha256":
            raise ValueError("cli_identity_required")
        cli = held["path"]
        zcode_profile = None
        if role == "zcode":
            zcode_profile = root / "zcode-profile"
            if (not zcode_profile.is_dir() or zcode_profile.resolve(strict=True) != zcode_profile
                    or directory_physical_identity(str(zcode_profile)).get("hasReparseAncestor")
                    or (zcode_profile / ".zcode").resolve() != zcode_profile / ".zcode"):
                raise ValueError("Z-Code CLI profile does not use the isolated deployment directory")
        reason = "spawn_error"
        if role == "zcode" and "requestedEffort" in effective_run:
            zcode_config = run_resources.enter_context(_zcode_effort_config(zcode_profile, held["pin"], effective_run))
        if role == "dsh":
            patch = _dsh_model_patch(effective_run)
            dsh_selection_digest = digest(patch) if patch is not None else None
            if used_cached_session and cached.get("dshSelectionDigest") != dsh_selection_digest:
                for field in ("resumeSessionId", "resumeTaskId", "resumeWorkspace", "resumeTurns"):
                    effective_run.pop(field, None)
                used_cached_session, cached_ratio = False, 0.0
            if patch is not None:
                patch_dir = tempfile.TemporaryDirectory(prefix="teamup-dsh-model-", ignore_cleanup_errors=True)
                dsh_patch = Path(patch_dir.name) / "selected-model.json"
                dsh_patch.write_text(json.dumps(patch, ensure_ascii=True), encoding="utf-8")
        reason = "prompt_invalid"
        _ = command(role, cli, workspace, effective_run, dsh_patch=dsh_patch, zcode_config=zcode_config)
        reason = "spawn_error"
        verify_material = effective_run.get("verifyMaterial") if isinstance(effective_run, dict) else None
        raw_deadline = effective_run.get("deadline") if isinstance(effective_run, dict) else None
        card_timeout = effective_run.get("timeoutSeconds", RUN_TIMEOUT)
        if "timeoutSeconds" in effective_run and (type(card_timeout) is not int or not 300 <= card_timeout <= 2700):
            raise ValueError("bad_card_timeout")
        if type(raw_deadline) in (int, float) and math.isfinite(float(raw_deadline)):
            raw_rem = float(raw_deadline) - time.time()
            job_budget = 0.0 if raw_rem <= 0.0 else min(float(card_timeout), float(raw_rem))
        else:
            raw_rem = effective_run.get("remainingSeconds", RUN_TIMEOUT) if isinstance(effective_run, dict) else RUN_TIMEOUT
            if type(raw_rem) in (int, float) and math.isfinite(float(raw_rem)):
                job_budget = 0.0 if float(raw_rem) <= 0.0 else min(float(card_timeout), float(raw_rem))
            else:
                job_budget = float(card_timeout)
        can_salvage = (verify_material is not None and effective_run.get("allowTimeoutSalvage") is True
                       and "poolCardId" in effective_run and type(raw_deadline) in (int, float)
                       and math.isfinite(raw_deadline))
        job_deadline = time.monotonic() + job_budget
        prior_turns = int(effective_run.get("resumeTurns") or 0) if _valid_resume_session_id(role, effective_run) else 0
        raw_max_rework = effective_run.get("maxReworkTurns", 1) if verify_material is not None else 1
        try:
            rem_cap = max(1, SESSION_REUSE_MAX_TURNS - max(0, prior_turns))
            max_turns = max(1, min(rem_cap, int(raw_max_rework)))
        except (TypeError, ValueError):
            max_turns = 1
        ratios = [effective_run.get(key, 0.0) for key in ("initialContextRatio", "contextRatio")]
        cur_ctx_ratio = max([cached_ratio] + [
            value if type(value) in (int, float) and 0 <= value <= 1 else 1.0 for value in ratios
        ])
        session_turns = prior_turns
        rework_turns = 0
        session_reused_count = 0
        session_reset_count = 0
        cumulative_chars = 0
        last_turn_sid = ""
        rework_feedback = ""
        advisor_consulted = False
        repo_map_summary = ""
        try:
            from trisession.repo_map import build_repo_map_summary

            repo_map_summary = build_repo_map_summary(workspace, effective_run.get("writePaths") or ())
        except OSError:
            repo_map_summary = ""
        def launch(argv):
            remaining = job_deadline - time.monotonic()
            if stop.is_set():
                return HeadlessProcessResult("cancelled", 1, b"", b"")
            if remaining <= 0:
                return HeadlessProcessResult("timeout", 1, b"", b"")
            env = _child_env(role, zcode_profile=zcode_profile, zcode_config=zcode_config, zcode_executable=cli,
                             kimi_effort=effective_run.get("requestedEffort"))
            nonlocal cli_elapsed
            launched_at = time.monotonic()
            sandbox_abort = threading.Event() if role in ("codex", "dsh") else None
            kwargs = {"env": env, "stall_timeout": STALL_TIMEOUT_SECONDS,
                      "no_fs_change_timeout": NO_FS_CHANGE_TIMEOUT_SECONDS}
            if role in ("zcode", "kimicode", "antigravity"):
                kwargs["output_limit"] = 64 * 1024 * 1024
            codex_obs = _live_sandbox_watcher(role, sandbox_abort) if sandbox_abort is not None else None
            if codex_obs is not None and progress_tracker is not None:
                def _combined_output(stream, chunk):
                    progress_tracker.observe_output(stream, chunk)
                    codex_obs(stream, chunk)
                kwargs["on_output"] = _combined_output
            elif codex_obs is not None:
                kwargs["on_output"] = codex_obs
            elif progress_tracker is not None:
                kwargs["on_output"] = progress_tracker.observe_output
            if progress_tracker is not None:
                progress_tracker.begin_turn()
                kwargs["on_progress"] = progress_tracker.observe_progress
                kwargs["is_waiting_background"] = progress_tracker.is_waiting_background
            if role == "codex":
                kwargs["use_default_desktop"] = True
            is_cancelled = (lambda: stop.is_set() or sandbox_abort.is_set()) if sandbox_abort is not None else stop.is_set
            try:
                res = run_headless_process(argv, workspace, timeout=remaining,
                                           cancelled=is_cancelled, **kwargs)
                if (sandbox_abort is not None and sandbox_abort.is_set() and not stop.is_set()
                        and (res.status == "cancelled" or res.exit_code != 0)):
                    return HeadlessProcessResult("exited", 0xC0000142, res.stdout, res.stderr)
                return res
            finally:
                cli_elapsed += time.monotonic() - launched_at

        for turn_idx in range(1, max_turns + 1):
            if stop.is_set():
                outcome, reason, native_id = "cancelled", "cancelled", None
                break
            rem_budget = job_deadline - time.monotonic()
            if rem_budget <= 1.0:
                outcome, reason, native_id = "timed_out", "timed_out", None
                break

            turn_run = dict(effective_run)
            if turn_idx == 1 and repo_map_summary:
                turn_run["repoMapSummary"] = repo_map_summary
            if turn_idx > 1:
                turn_run["reworkFeedback"] = rework_feedback
                total_turns_so_far = session_turns
                if (
                    role in _SESSION_REUSE_ROLES
                    and last_turn_sid
                    and _SAFE_SESSION_ID_RE.fullmatch(last_turn_sid)
                    and cur_ctx_ratio < SESSION_REUSE_CONTEXT_CAP
                    and total_turns_so_far < SESSION_REUSE_MAX_TURNS
                ):
                    turn_run["resumeSessionId"] = last_turn_sid
                    turn_run["resumeTaskId"] = task_id
                    turn_run["resumeWorkspace"] = str(workspace)
                    turn_run["resumeTurns"] = total_turns_so_far
                    session_reused_count += 1
                else:
                    turn_run.pop("resumeSessionId", None)
                    turn_run.pop("resumeWorkspace", None)
                    turn_run["resumeTurns"] = 0
                    prior_turns = 0
                    session_reset_count += 1
            elif _valid_resume_session_id(role, turn_run):
                session_reused_count += 1

            argv = command(role, cli, workspace, turn_run, dsh_patch=dsh_patch, zcode_config=zcode_config)
            reused = bool(_valid_resume_session_id(role, turn_run))
            session_turns = session_turns + 1 if reused else 1
            rework_turns = turn_idx
            verify_failure = None
            pre_turn_tree_sig = (_snapshot_worktree_state(workspace, job_deadline, stop.is_set,
                                                                    **({"readonly_mounts": effective_run["readonlyMounts"]}
                                                                       if effective_run.get("readonlyMounts") else {}))
                                 if can_salvage or (turn_idx == 1 and used_cached_session and reused) else None)
            _emit_desktop_event(on_event, task_id=task_id, role=role, kind="worker_progress",
                                text=f"{role} headless CLI job started (turn {turn_idx})",
                                meta={"runId": effective_run.get("id"),
                                      "prefixSha256": prefix_fingerprint(role, turn_run),
                                      "sessionReused": reused})
            result = launch(argv)
            stdout, stderr, code = result.stdout, result.stderr, result.exit_code
            # JSONL framing, progress and repeated tool metadata are not context.
            cumulative_chars += sum(map(len, argv))
            cur_ctx_ratio = _measure_worker_context_ratio(stdout, cumulative_chars, cur_ctx_ratio)

            outcome, reason, native_id = _worker_outcome(role, result)
            if outcome != "completed":
                stderr_text = stderr.decode("utf-8", errors="replace")
                if (
                    turn_idx == 1
                    and "poolCardId" not in effective_run
                    and used_cached_session
                    and reused
                    and outcome == "cli_failed"
                    and code != 0
                    and not stdout.strip()
                    and _STALE_SESSION_STDERR_RE.fullmatch(stderr_text.strip())
                    and pre_turn_tree_sig is not None and not stop.is_set()
                    and _snapshot_worktree_state(workspace, job_deadline, stop.is_set,
                                                                    **({"readonly_mounts": effective_run["readonlyMounts"]}
                                                                       if effective_run.get("readonlyMounts") else {})) == pre_turn_tree_sig
                    and (job_deadline - time.monotonic()) > 10.0
                ):
                    used_cached_session = False
                    effective_run.pop("resumeSessionId", None)
                    effective_run.pop("resumeWorkspace", None)
                    effective_run["resumeTurns"] = 0
                    session_turns = 1
                    session_reset_count += 1
                    if isinstance(session_cache, dict):
                        session_cache.pop(role, None)
                    # Retry fresh Turn 1 once ONLY on explicit stale-session nonzero exit with untouched worktree
                    turn_run_fresh = dict(effective_run)
                    argv = command(role, cli, workspace, turn_run_fresh, dsh_patch=dsh_patch, zcode_config=zcode_config)
                    result = launch(argv)
                    stdout, stderr, code = result.stdout, result.stderr, result.exit_code
                    cumulative_chars = sum(map(len, argv))
                    cur_ctx_ratio = _measure_worker_context_ratio(stdout, cumulative_chars)
                    outcome, reason, native_id = _worker_outcome(role, result)
                if outcome == "timed_out" and can_salvage and not stop.is_set() and pre_turn_tree_sig is not None:
                    salvage_deadline = time.monotonic() + min(120.0, raw_deadline - time.time() - 60.0)
                    post_turn_tree_sig = _snapshot_worktree_state(workspace, salvage_deadline, stop.is_set,
                                                                      effective_run.get("readonlyMounts"))
                    if (post_turn_tree_sig is not None and post_turn_tree_sig != pre_turn_tree_sig
                            and not stop.is_set() and _worker_diagnostic(result) is None):
                        try:
                            salvage = verify_hooks.run_lease_verify_hooks(
                                workspace, verify_material, deadline_mono=salvage_deadline, cancelled=stop.is_set,
                                **({"readonly_mounts": effective_run["readonlyMounts"]}
                                   if effective_run.get("readonlyMounts") else {}),
                            )
                        except verify_hooks.VerifyHookError:
                            salvage = {}
                        checks = salvage.get("checks") or []
                        if (salvage.get("configured") is True and salvage.get("ok") is True
                                and not salvage.get("blockedHandback") and salvage.get("worktreeSha256")
                                and checks and all(check.get("ok") is True for check in checks)
                                and not stop.is_set() and time.monotonic() < salvage_deadline):
                            try:
                                native_id = session_id(role, stdout.decode("utf-8-sig"))
                            except (UnicodeError, ValueError):
                                native_id = None
                            if not isinstance(native_id, str) or not 0 < len(native_id) <= 256:
                                native_id = "salvaged:" + str(effective_run["id"])
                                salvaged_session_override = True
                            outcome, reason, code = "completed", "completed", 0
                            verify_extra = {
                                "verifyConfigSha256": salvage["configSha256"],
                                "verifyPassedCount": salvage["passedCount"],
                                "verifyRequiredPassed": salvage["requiredPassedCount"],
                                "verifyRunId": str(effective_run["id"]),
                                "verifyWorktreeSha256": salvage["worktreeSha256"],
                                "salvagedAfterTimeout": True,
                            }
                        else:
                            verify_failure = verify_hooks.verify_failure_from_checks(salvage, require_all=True, worktree_root=workspace)
                if stop.is_set():
                    outcome, reason, native_id = "cancelled", "cancelled", None
                    verify_failure = None
                    verify_extra.clear()
                if outcome != "completed" or verify_extra.get("salvagedAfterTimeout"):
                    break

            last_turn_sid = native_id.strip()
            if verify_material is not None:
                try:
                    v_res = verify_hooks.run_lease_verify_hooks(
                        workspace,
                        verify_material,
                        deadline_mono=job_deadline,
                        cancelled=stop.is_set,
                        **({"readonly_mounts": effective_run["readonlyMounts"]}
                           if effective_run.get("readonlyMounts") else {}),
                    )
                except verify_hooks.VerifyHookError as exc:
                    outcome, reason, native_id = "cli_failed", exc.code, None
                    break
                if v_res.get("configured"):
                    if v_res.get("blockedHandback"):
                        r_code = str(v_res.get("reasonCode") or "verify_hook_failed")
                        verify_failure = verify_hooks.verify_failure_from_checks(v_res, worktree_root=workspace)
                        if verify_failure:
                            name, check_exit = verify_failure["checkName"], verify_failure["exitCode"]
                            rework_feedback = f"{name}(exit={check_exit}): {verify_failure['outputPreview']}"
                        else:
                            rework_feedback = r_code
                        if r_code == "cancelled" or stop.is_set():
                            outcome, reason, native_id = "cancelled", "cancelled", None
                            break
                        if r_code == "verify_hook_timeout":
                            outcome, reason, native_id = "cli_failed", "verify_hook_timeout", None
                            break
                        if turn_idx < max_turns and (job_deadline - time.monotonic()) > 30.0:
                            # Stage 2: After Turn 2 self-micro-repair still fails, consult a cross-end
                            # read-only technical advisor (plan-only, isolated temp dir) and feed its
                            # fix plan back into the original worker's still-hot session for Turn 3.
                            if (turn_idx >= 2 and not advisor_consulted and isinstance(advisor_pins, dict)
                                    and cur_ctx_ratio < SESSION_REUSE_CONTEXT_CAP
                                    and verify_failure is not None
                                    and (job_deadline - time.monotonic()) > 120.0):
                                advisor_consulted = True
                                try:
                                    from trisession.advisor import consult_read_only_advisor, select_advisor_role

                                    adv_role = select_advisor_role(role, advisor_pins)
                                    if adv_role and adv_role in advisor_pins:
                                        adv_proof = {"public_dir": root / "public"} if adv_role == "codex" else {}
                                        with verified_cli(adv_role, advisor_pins[adv_role], allow_opt_in=allow_opt_in, **adv_proof) as adv_held:
                                            adv_res = consult_read_only_advisor(
                                                advisor_role=adv_role,
                                                advisor_cli=adv_held["path"],
                                                workspace=workspace,
                                                run=effective_run,
                                                verify_failure=verify_failure,
                                                env=_child_env(adv_role),
                                                timeout_sec=min(60.0, max(15.0, job_deadline - time.monotonic() - 90.0)),
                                                cancelled=stop.is_set,
                                            )
                                        _emit_desktop_event(
                                            on_event, task_id=task_id, role=role, kind="advisor_consult",
                                            text=f"{adv_role} advisor -> {adv_res.get('verdict')}",
                                            meta={"advisorRole": adv_role, "verdict": adv_res.get("verdict"),
                                                  "elapsedSec": adv_res.get("elapsedSec")},
                                        )
                                        if adv_res.get("verdict") == "escalate_execution":
                                            outcome, reason, native_id = "cli_failed", r_code, None
                                            break
                                        if adv_res.get("ok") and adv_res.get("feedback"):
                                            rework_feedback = rework_feedback + "\n\n" + str(adv_res["feedback"])
                                except JobDrainUnverified:
                                    raise
                                except Exception:
                                    pass
                            outcome, reason, native_id = "cli_failed", r_code, None
                            continue
                        outcome, reason, native_id = "cli_failed", r_code, None
                        break
                    wt_sha = str(v_res.get("worktreeSha256") or "")
                    if not wt_sha:
                        try:
                            wt_sha = verify_hooks.compute_worktree_content_sha256(
                                workspace, deadline_mono=job_deadline, cancelled=stop.is_set
                            )
                        except verify_hooks.VerifyHookError as exc:
                            if exc.code == "cancelled" or stop.is_set():
                                outcome, reason, native_id = "cancelled", "cancelled", None
                            else:
                                outcome, reason, native_id = "cli_failed", exc.code, None
                            break
                    verify_extra = {
                        "verifyConfigSha256": v_res["configSha256"],
                        "verifyPassedCount": v_res["passedCount"],
                        "verifyRequiredPassed": v_res["requiredPassedCount"],
                        "verifyRunId": str(effective_run.get("id") or ""),
                        "verifyWorktreeSha256": wt_sha,
                        "reworkTurns": rework_turns,
                        "sessionReusedCount": session_reused_count,
                        "sessionResetCount": session_reset_count,
                        "contextRatioMilli": max(0, min(1000, int(round(cur_ctx_ratio * 1000)))),
                    }
                    break
            break
    except JobLaunchUnstarted as exc:
        outcome, reason, native_id = "launch_failed", "launch_failed", None
        win_error = exc.winerror
    except JobDrainUnverified:
        outcome, reason, native_id = "launch_failed", "spawn_error", None
    except (KeyError, OSError, TypeError, ValueError) as exc:
        outcome, native_id = "launch_failed", None
        if isinstance(exc, ValueError) and str(exc) in ("bad_model_override", "bad_effort_override"):
            reason = str(exc)
        elif reason not in ("worktree_identity", "cli_pin", "prompt_invalid"):
            reason = "spawn_error"
        win_error = getattr(exc, "winerror", None)
    finally:
        try:
            run_resources.close()
        except (OSError, ValueError) as exc:
            outcome, reason, native_id = "launch_failed", "spawn_error", None
            win_error = getattr(exc, "winerror", None)
            verify_extra.clear()
        if patch_dir is not None:
            patch_dir.cleanup()
    if isinstance(session_cache, dict):
        if (outcome == "completed" and not salvaged_session_override and role in _SESSION_REUSE_ROLES
                and isinstance(native_id, str) and _SAFE_SESSION_ID_RE.fullmatch(native_id.strip())):
            if session_turns >= SESSION_REUSE_MAX_TURNS or cur_ctx_ratio >= SESSION_REUSE_CONTEXT_CAP:
                session_cache.pop(role, None)
            else:
                clean_sid = native_id.strip()
                session_cache[role] = {
                    "taskId": task_id,
                    **receipt_identity,
                    **{field: effective_run[field] for field in ("requestedModel", "requestedEffort") if field in effective_run},
                    **({"dshSelectionDigest": dsh_selection_digest} if role == "dsh" else {}),
                    **({"zcodeSelectionDigest": effective_run["zcodeSelectionDigest"]}
                       if role == "zcode" and "requestedEffort" in effective_run else {}),
                    "sessionId": clean_sid,
                    "workspace": str(workspace),
                    "workspaceIdentity": list(effective_run["workspaceIdentity"]),
                    "turns": session_turns,
                    "contextRatio": cur_ctx_ratio,
                }
        else:
            session_cache.pop(role, None)
    receipt = {"outcome": outcome, "reasonCode": reason, "exitCode": code,
               "runtimeMs": min(3600000, max(0, int(cli_elapsed * 1000))),
               "outputSha256": hashlib.sha256(len(stdout).to_bytes(8, "big") + stdout + stderr).hexdigest(),
               "sessionSha256": hashlib.sha256(native_id.encode()).hexdigest() if outcome == "completed" else "",
               **verify_extra, **receipt_identity,
               **({"win32Error": win_error} if type(win_error) is int and 0 < win_error < 2**32 else {})}
    if verify_failure and (outcome == "timed_out" or outcome == "cli_failed"
                           and reason in ("verify_hook_failed", "verify_hook_timeout")):
        receipt["verifyFailure"] = verify_failure
    if outcome == "completed" or reason in ("verify_hook_failed", "verify_hook_timeout"):
        observed = _worker_diagnostic(result)
        if observed:
            # A successful turn can include a refused tool. Resolve it against the sealed diff.
            field = "sandboxFailureObserved" if observed == "sandbox_failed" else "toolPermissionDeniedObserved"
            receipt[field] = True
    if (role == "dsh" and (reason == "sandbox_failed" or receipt.get("sandboxFailureObserved"))
            and _dsh_acl_failure(result)):
        receipt["dshSandboxAclFailed"] = True
    if outcome == "completed":
        actual = _actual_model(role, stdout, native_id)
        if actual:
            receipt["actualModel"] = actual
        natural_summary = _extract_natural_summary(role, stdout)
        if natural_summary and len(natural_summary) <= 240 and redact_secrets_only(natural_summary) == natural_summary:
            receipt["finalSummary"] = natural_summary
        _emit_desktop_event(on_event, task_id=task_id, role=role, kind="worker_handback",
                            text=f"{role} headless CLI job finished",
                            meta={"exitCode": code, **verify_extra})
    else:
        _emit_desktop_event(on_event, task_id=task_id, role=role, kind="worker_blocked",
                            text=f"{role} headless CLI failed ({reason})",
                            meta={"outcome": outcome, "reasonCode": reason, "exitCode": code})
    return receipt


def _advertised_models(probed):
    models, efforts = {}, {}
    selection_digest = None
    for host, item in probed.items():
        if item.get("stale"):
            continue
        entries = item["availableModels"][:128]
        if host == "zcode":
            pin = item.get("effortSelectionDigest")
            if (item.get("source") != "zcode_verified_profile" or not item.get("supportsEffortOverride")
                    or not isinstance(pin, str) or not HEX.fullmatch(pin)):
                continue
            entries = [entry for entry in entries if entry["id"] == item.get("defaultModel")
                       and not entry.get("effortLocked") and len(entry.get("supportedEfforts", ())) >= 2]
            if entries:
                selection_digest = pin
        elif not ROLE_CLI_FLAGS.get(host):
            continue
        elif host == "antigravity" and not item.get("supportsCliOverride"):
            continue
        models[host] = [entry["id"] for entry in entries]
        if host in ROLE_EFFORT_OVERRIDES:
            efforts[host] = {entry["id"]: entry["supportedEfforts"] for entry in entries
                             if entry.get("supportedEfforts") and not entry.get("effortLocked")}
    return models, efforts, selection_digest


def _completed_worker_result(future):
    try:
        return future.result()
    except Exception:
        # An unexpected worker exception can occur after the vendor started.
        # Return a failed lease without exposing the exception or retrying work.
        return {"outcome": "launch_failed", "reasonCode": "spawn_error", "exitCode": 1, "sessionSha256": "",
                "outputSha256": hashlib.sha256(bytes(8)).hexdigest()}


@dataclass
class _WorkerRun:
    run_id: str
    future: Future
    stop: threading.Event
    progress: _LiveProgressTracker | None = None
    finish_result: dict | None = None
    finish_retry_at: float = 0.0
    finish_retry_delay: int = 1

    def poll(self, call, role):
        """Return true once the finish request has a definitive response."""
        if not self.future.done():
            extra = {"liveProgress": self.progress.snapshot()} if self.progress is not None else {}
            response = call(role, "headless_status", runId=self.run_id, **extra)
            if response and ((response.get("ok") is True and response.get("active") is False)
                             or response.get("code") == "headless_run_stale"):
                self.stop.set()
            return False
        if time.monotonic() < self.finish_retry_at:
            return False
        if self.finish_result is None:
            self.finish_result = _completed_worker_result(self.future)
        response = call(role, "headless_finish", runId=self.run_id, result=self.finish_result)
        if response is None:
            return False
        if (not response or response.get("state") == "verifying"
                or response.get("code") in ("headless_storage_unavailable", "pipe_handler_error")):
            # Retain the exact stop evidence and keep this role occupied while the ledger recovers.
            self.finish_retry_at = time.monotonic() + self.finish_retry_delay
            self.finish_retry_delay = min(2 * self.finish_retry_delay, IDLE_WAIT_SECONDS)
            return False
        return True


def _runner_pipe_timeout(op, configured):
    return min(2.0, configured) if op == "headless_status" else max(15.0, configured)


def main():
    from trisession.cli_repin import desktop_pin

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public", required=True, type=Path)
    public = parser.parse_args().public
    config_path = public / "headless-runner.json"
    descriptor = load_coordinator_client(public)
    if not descriptor or not verify_protected_path(config_path):
        raise PermissionError("protected runner enrollment unavailable")
    config = json.loads(config_path.read_bytes())
    caller = get_current_windows_token_identity()
    configured_roles = tuple(role for role in SUPPORTED_CLI_ROLES if role in (config.get("cli") or {}))
    if (not caller.identity_complete or caller.source != "windows_process_token"
            or caller.integrity_level != "Medium" or caller.elevated is not False or caller.is_admin is not False
            or caller.ui_access is not False or caller.user_sid != config.get("desktopSid")
            or not caller.session_id or caller.session_id != active_console_session_id()
            or not isinstance(config.get("cli"), dict) or not configured_roles
            or not set(ROLES) <= set(config["cli"]) <= set(SUPPORTED_CLI_ROLES)
            or not HEX.fullmatch(config["credential"])):
        raise PermissionError("registered Medium desktop required")

    catalog = {}
    effort_catalog = {}
    zcode_selection_digest = None
    runner_instance_id = secrets.token_hex(16)
    runner_mutex = None
    if os.name == "nt":
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        k32.ReleaseMutex.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        mutex_tag = hashlib.sha256(str(public.resolve()).lower().encode("utf-8")).hexdigest()[:16]
        runner_mutex = k32.CreateMutexW(None, True, f"Local\\TeamUpHeadlessRunner-{mutex_tag}")
        if not runner_mutex:
            return 1
        if ctypes.get_last_error() == 183:
            k32.CloseHandle(runner_mutex)
            return 0

    def pipe_exchange(op, payload):
        try:
            reply = call_admin_pipe(
                descriptor["coordinator_pipe"], payload,
                timeout_sec=_runner_pipe_timeout(op, descriptor["pipe_io_timeout_sec"]),
                expected_server_sid=descriptor["service_sid"], expected_server_mode=descriptor["service_sid_mode"],
                require_server_identity=True,
            )
            return reply if isinstance(reply, dict) else {}
        except (OSError, ValueError, RuntimeError):
            return {}

    def call(role, op, **values):
        pending = inflight.get(role)
        if pending is not None:
            sent_op, sending = pending
            if not sending.done():
                return None
            del inflight[role]
            if sent_op == op:
                return sending.result()
        if op == "headless_take" and role in take_payloads:
            inflight[role] = op, exchanges.submit(pipe_exchange, op, take_payloads[role])
            return None
        observation = observations.get(role)
        if op in ("headless_take", "headless_status", "headless_finish"):
            values["cliIdentity"] = observation[0] if observation is not None else None
            values["runnerInstanceId"] = runner_instance_id
        if op in ("headless_take", "headless_status"):
            if values.get("cliIdentity") is None and op == "headless_take":
                # An authenticated unavailable heartbeat retires the last observed identity.
                values = {"runId": values["runId"], "cliIdentity": None, "runnerInstanceId": runner_instance_id}
            if (role in catalog or role == "zcode") and (op == "headless_status" or values.get("cliIdentity") is not None):
                values["availableModels"] = catalog.get(role, [])
                if effort_catalog.get(role):
                    values["availableEfforts"] = effort_catalog[role]
                if role == "zcode" and zcode_selection_digest:
                    values["zcodeSelectionDigest"] = zcode_selection_digest
        payload = {"op": op, "role": role, "runnerProof": config["credential"], **values}
        if op == "headless_take":
            # A timed-out response may have granted the original lease. Keep
            # its identity and catalog, even when a newer probe completes.
            take_payloads[role] = payload
        inflight[role] = op, exchanges.submit(pipe_exchange, op, payload)
        return None

    take_payloads = {}
    inflight = {}
    running = {}
    requests = {}
    idle_until = {}
    session_cache = {}
    dep_id = str(descriptor.get("deployment_id") or "")
    observations = {}
    enrollment_pins = config["cli"].copy()
    repin_generations = {}

    def read_runtime_pins(roles):
        updates = {}
        for role in roles:
            try:
                updates[role] = desktop_pin(public, role, descriptor=descriptor, credential=config["credential"])
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                continue
        return updates

    def probe(pins, generations):
        observed = {}
        report = probe_configured_clis({"cli": pins}, deployment_id=dep_id, observations=observed, public_dir=public,
                                       repin_generations=generations)
        transient = {role for role, health in report["roles"].items()
                     if health.get("errorCode") == "cli_probe_error"}
        transient.update(role for role in pins if role not in report["roles"])
        try:
            credential_stamp = _cli_file_state(zcode_paths)
            probed = probe_host_models(public_dir=public, zcode_profile_dir=zcode_profile)["roles"]
            if credential_stamp != _cli_file_state(zcode_paths):
                probed = {role: entry for role, entry in probed.items() if role != "zcode"}
            soft_catalog = {role for role, entry in probed.items() if entry.get("stale") and role != "zcode"}
            return observed, transient, soft_catalog, _advertised_models(probed), credential_stamp
        except Exception:
            return observed, transient, set(pins), ({}, {}, None), None

    if "zcode" in configured_roles:
        _recover_zcode_attempts(public.parent / "zcode-profile")
    last_health_probe = -float("inf")
    next_pin_check = 0
    refresh = pin_refresh = None
    catalog_at = {}
    observation_at = {}
    zcode_profile = public.parent / "zcode-profile"
    zcode_paths = (zcode_profile / ".zcode/v2/provider_config.json", zcode_profile / "host-credentials-status.json")
    zcode_version = None
    probe_pins = config["cli"].copy()
    probe_generations = repin_generations.copy()
    def _release_runner_mutex():
        if runner_mutex:
            try:
                k32.ReleaseMutex(runner_mutex)
                k32.CloseHandle(runner_mutex)
            except OSError:
                pass

    with ExitStack() as stack:
        stack.callback(_release_runner_mutex)
        workers = stack.enter_context(ThreadPoolExecutor(max_workers=len(configured_roles)))
        exchanges = stack.enter_context(ThreadPoolExecutor(max_workers=len(configured_roles)))
        probes = stack.enter_context(ThreadPoolExecutor(max_workers=2))
        try:
            while caller.session_id == active_console_session_id():
                now = time.monotonic()
                pins_changed = False
                if pin_refresh is not None and pin_refresh.done():
                    try:
                        refreshed_pins = pin_refresh.result()
                    except Exception:
                        refreshed_pins = {}
                    for role, (pin, generation) in refreshed_pins.items():
                        if role not in running and role not in take_payloads and (generation != repin_generations.get(role, 0)
                                                    or config["cli"][role] != pin):
                            config["cli"][role] = pin
                            repin_generations[role] = generation
                            session_cache.pop(role, None)
                            pins_changed = True
                    pin_refresh = None
                if pin_refresh is None and now >= next_pin_check:
                    roles = tuple(role for role in ("dsh", "zcode") if role in configured_roles and role not in running)
                    if roles:
                        pin_refresh = probes.submit(read_runtime_pins, roles)
                    next_pin_check = now + 5
                if pins_changed:
                    last_health_probe = -float("inf")
                    for role in configured_roles:
                        if (probe_pins.get(role) != config["cli"][role]
                                or probe_generations.get(role) != repin_generations.get(role)):
                            observations.pop(role, None)
                            catalog.pop(role, None)
                            effort_catalog.pop(role, None)
                            if role == "zcode":
                                zcode_selection_digest = None
                if refresh is not None and refresh.done():
                    try:
                        observed, transient, soft_catalog, (models, efforts, selection), stamp = refresh.result()
                    except Exception:
                        observed, transient, soft_catalog = {}, set(configured_roles), set(configured_roles)
                        models, efforts, selection, stamp = {}, {}, None, None
                    if probe_pins == config["cli"] and probe_generations == repin_generations:
                        for role in observed:
                            observation_at[role] = now
                        for role in transient:
                            if role in observations and now - observation_at.get(role, -float("inf")) < 300:
                                observed[role] = observations[role]
                        for role, updated in observed.items():
                            prior = observations.get(role)
                            if models.get(role):
                                catalog_at[role] = now
                                if role == "zcode":
                                    zcode_version = stamp
                            elif (prior and prior == updated and catalog.get(role)
                                  and now - catalog_at.get(role, -float("inf")) < 300
                                  and role in soft_catalog
                                  and (role != "zcode" or _cli_file_state(zcode_paths) == zcode_version)):
                                models[role] = catalog[role]
                                efforts[role] = effort_catalog.get(role, {})
                                if role == "zcode":
                                    selection = zcode_selection_digest
                        observations = observed
                        catalog = {role: rows for role, rows in models.items() if role in observations}
                        effort_catalog = {role: rows for role, rows in efforts.items() if role in catalog}
                        zcode_selection_digest = selection if "zcode" in catalog else None
                    refresh = None
                changed_files = {role for role, (_, paths, state) in observations.items()
                                 if _cli_file_state(paths) != state}
                for changed_role in changed_files:
                    observations.pop(changed_role, None)
                    catalog.pop(changed_role, None)
                    effort_catalog.pop(changed_role, None)
                    if changed_role == "zcode":
                        zcode_selection_digest = None
                zcode_changed = zcode_selection_digest is not None and _cli_file_state(zcode_paths) != zcode_version
                if zcode_changed:
                    catalog.pop("zcode", None)
                    effort_catalog.pop("zcode", None)
                    zcode_selection_digest = None
                if changed_files or zcode_changed:
                    last_health_probe = -float("inf")
                if refresh is None and now - last_health_probe >= 60.0:
                    probe_pins = config["cli"].copy()
                    probe_generations = repin_generations.copy()
                    refresh = probes.submit(probe, probe_pins, probe_generations)
                    last_health_probe = now
                if refresh is not None and not refresh.done() and now - last_health_probe < 2 and not observations:
                    time.sleep(0.25)
                    continue
                for role in configured_roles:
                    if role in running:
                        if running[role].poll(call, role):
                            del running[role]
                            del requests[role]
                        continue
                    if idle_until.get(role, 0) > time.monotonic():
                        continue
                    if role not in requests:
                        requests[role] = secrets.token_hex(32)
                    response = call(role, "headless_take", runId=requests[role])
                    if not response or response.get("code") in ("headless_storage_unavailable", "pipe_handler_error"):
                        continue
                    del take_payloads[role]
                    run = response.get("run")
                    if response.get("ok") and isinstance(run, dict) and (
                            run.get("id") == requests[role] or
                            run.get("poolTakeRequest") == requests[role] and
                            HEX.fullmatch(str(run.get("id") or ""))):
                        stop = threading.Event()
                        tracker = _LiveProgressTracker(role=role)
                        result = workers.submit(
                            run_job, role, config["cli"][role], public.parent, run, stop,
                            allow_opt_in=True, session_cache=session_cache,
                            enrollment_pin=enrollment_pins[role], repin_generation=repin_generations.get(role, 0),
                            progress_tracker=tracker, advisor_pins=config["cli"].copy(),
                        )
                        running[role] = _WorkerRun(run["id"], result, stop, progress=tracker)
                    elif response:
                        del requests[role]
                        wait = response.get("waitSeconds")
                        if (response.get("ok") is True and run is None and type(wait) is int
                                and 1 <= wait <= IDLE_WAIT_SECONDS):
                            idle_until[role] = time.monotonic() + wait
                wake = min((idle_until.get(role, 0) for role in configured_roles if role not in running), default=0)
                time.sleep(max(0.4, min(IDLE_WAIT_SECONDS, wake - time.monotonic())) if not (running or inflight) else 0.3)
        finally:
            for probe_future in (refresh, pin_refresh):
                if probe_future is not None:
                    probe_future.cancel()
            for run in running.values():
                run.stop.set()
            for _, exchange in inflight.values():
                exchange.cancel()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
