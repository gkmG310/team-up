"""Clean 6-end CLI discovery, argv builder, JSONL parsers, and runner for Team Up v0.3.0."""
from __future__ import annotations

from dataclasses import dataclass, field
import glob
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable

from trisession.headless_job import run_headless_process
from trisession.readable_diff import redact_secrets_only
from trisession.repo_map import build_repo_map_summary

from . import SUPPORTED_ROLES

_MAX_PROMPT_CHARS = 28_000
_AGY_VARIANT_RE = re.compile(r"-(?:low|medium|high|minimal|max|thinking)$", re.I)


@dataclass
class HostCliInfo:
    role: str
    configured: bool
    exe: str = ""
    version: str = ""
    status: str = "missing"
    reason: str = ""
    extra: dict[str, str] = field(default_factory=dict)


@dataclass
class WorkerRunOutcome:
    completed: bool
    exit_code: int | None = None
    reason_code: str = ""
    session_id: str = ""
    actual_model: str = ""
    summary: str = ""
    parsed_completed: bool = False
    elapsed_sec: float = 0.0
    cpu_seconds: float = 0.0
    output_bytes: int = 0
    fs_changes: int = 0
    stdout_tail: str = ""
    stderr_tail: str = ""
    early_stopped: bool = False


def _discover_codex_exe() -> str:
    # 1) Query HKCU AppModel Repository via winreg (<1ms, works without listing C:\Program Files\WindowsApps)
    if os.name == "nt":
        try:
            import winreg
            reg_path = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
                matches: list[str] = []
                idx = 0
                while True:
                    try:
                        sub = winreg.EnumKey(key, idx)
                        idx += 1
                    except OSError:
                        break
                    if sub.startswith("OpenAI.Codex_"):
                        try:
                            with winreg.OpenKey(key, sub) as sk:
                                root_dir, _ = winreg.QueryValueEx(sk, "PackageRootFolder")
                            cand = Path(str(root_dir)) / "app" / "resources" / "codex.exe"
                            if cand.is_file():
                                matches.append(str(cand))
                        except OSError:
                            continue
                if matches:
                    matches.sort(reverse=True)
                    return matches[0]
        except OSError:
            pass
    # 2) Fallback: direct glob (works when elevated) or PATH
    winapps = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
    candidates = sorted(
        glob.glob(str(winapps / "OpenAI.Codex_*_x64__2p2nqsd0c76g0" / "app" / "resources" / "codex.exe")),
        reverse=True,
    )
    for c in candidates:
        if Path(c).is_file():
            return c
    return shutil.which("codex.exe") or shutil.which("codex") or ""


def discover_host_clis() -> dict[str, HostCliInfo]:
    home = Path.home()
    out: dict[str, HostCliInfo] = {}

    # codex
    codex_exe = _discover_codex_exe()
    out["codex"] = HostCliInfo(
        role="codex", configured=bool(codex_exe), exe=codex_exe,
        status="ready" if codex_exe else "missing",
        reason="" if codex_exe else "未检测到 codex.exe",
    )

    # antigravity
    agy_cand = home / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    agy_exe = str(agy_cand) if agy_cand.is_file() else (shutil.which("agy.exe") or shutil.which("agy") or "")
    out["antigravity"] = HostCliInfo(
        role="antigravity", configured=bool(agy_exe), exe=agy_exe,
        status="ready" if agy_exe else "missing",
        reason="" if agy_exe else "未检测到 agy.exe",
    )

    # opencode
    oc_cands = [
        home / ".opencode" / "bin" / "opencode.exe",
        home / "AppData" / "Local" / "Programs" / "ai.opencode.desktop" / "resources" / "opencode-cli.exe",
    ]
    oc_exe = next((str(p) for p in oc_cands if p.is_file()), "") or (shutil.which("opencode-cli.exe") or shutil.which("opencode") or "")
    out["opencode"] = HostCliInfo(
        role="opencode", configured=bool(oc_exe), exe=oc_exe,
        status="ready" if oc_exe else "missing",
        reason="" if oc_exe else "未检测到 opencode-cli.exe",
    )

    # kimicode
    kimi_cand = home / ".kimi-code" / "bin" / "kimi.exe"
    kimi_exe = str(kimi_cand) if kimi_cand.is_file() else (shutil.which("kimi.exe") or shutil.which("kimi") or "")
    out["kimicode"] = HostCliInfo(
        role="kimicode", configured=bool(kimi_exe), exe=kimi_exe,
        status="ready" if kimi_exe else "missing",
        reason="" if kimi_exe else "未检测到 kimi.exe",
    )

    # zcode
    z_cands = [Path(r"D:\Zcode\ZCode.exe"), Path(r"C:\Zcode\ZCode.exe")]
    z_exe = next((str(p) for p in z_cands if p.is_file()), "")
    z_extra: dict[str, str] = {}
    if z_exe:
        z_dir = Path(z_exe).parent
        cjs = z_dir / "resources" / "glm" / "zcode.cjs"
        builtin = z_dir / "resources" / "config" / "provider" / "zcode-builtin.json"
        if cjs.is_file() and builtin.is_file():
            z_extra = {"cjs": str(cjs), "builtin": str(builtin)}
        else:
            z_exe = ""
    out["zcode"] = HostCliInfo(
        role="zcode", configured=bool(z_exe), exe=z_exe,
        status="ready" if z_exe else "missing",
        reason="" if z_exe else "未检测到 ZCode.exe",
        extra=z_extra,
    )

    # dsh
    dsh_cands = [
        Path(r"D:\Program Files (x86)\DSH\DeepSeek Harness.exe"),
        Path(r"C:\Program Files (x86)\DSH\DeepSeek Harness.exe"),
        Path(r"C:\Program Files\DSH\DeepSeek Harness.exe"),
    ]
    dsh_exe = next((str(p) for p in dsh_cands if p.is_file()), "")
    dsh_extra: dict[str, str] = {}
    if dsh_exe:
        asar = Path(dsh_exe).parent / "resources" / "app.asar"
        if asar.is_file():
            dsh_extra = {"cli_js": str(asar / "dsh" / "node_modules" / "@deepseek-ai" / "dsh-desktop-host" / "lib" / "cli.js")}
        else:
            dsh_exe = ""
    out["dsh"] = HostCliInfo(
        role="dsh", configured=bool(dsh_exe), exe=dsh_exe,
        status="ready" if dsh_exe else "missing",
        reason="" if dsh_exe else "未检测到 DeepSeek Harness.exe",
        extra=dsh_extra,
    )

    return out


def build_worker_prompt(
    *,
    task_ref: str,
    card_id: str,
    card_title: str,
    card_summary: str,
    workspace: Path,
    exclusive_paths: list[str],
    verify_commands: list[Any],
    rework_feedback: str = "",
) -> str:
    repo_map = ""
    try:
        repo_map = build_repo_map_summary(workspace, exclusive_paths)
    except Exception:
        repo_map = ""

    parts = [
        f"任务: {task_ref} / 卡片: {card_id} — {card_title}",
        f"工作目录: {workspace}",
        f"批准修改路径（严格禁止修改此范围之外的任何文件）:\n- " + "\n- ".join(exclusive_paths),
        f"执行要求:\n{card_summary}",
        "硬性约束:\n"
        "1. 直接落盘代码改动，非交互执行，不要提问澄清。\n"
        "2. 禁止执行 git commit / git push，也禁止修改批准路径之外的文件。\n"
        "3. 当前为 Team Up 无头单卡 Worker 批处理模式：严格禁止派生子 Agent，也禁止在单卡内发起多 Agent 对抗性审查（整批合入后由主控端统一执行全局对抗性审查）。\n"
        "4. 落盘后运行本卡验收门禁命令确认通过，随即输出简洁改动摘要并立即结束，不要做额外发散审查。",
    ]
    if verify_commands:
        cmds_txt = "\n".join(f"- {c}" for c in verify_commands[:6])
        parts.append(f"验收门禁命令（落盘后系统将自动运行）:\n{cmds_txt}")
    if rework_feedback:
        parts.append(f"上轮失败反馈与修复建议:\n{rework_feedback[:6000]}")
    if repo_map:
        parts.append(f"仓库结构速览:\n{repo_map}")

    prompt = "\n\n".join(parts)
    if len(prompt) > _MAX_PROMPT_CHARS:
        # Drop repo_map first, then trim feedback
        parts_no_map = [p for p in parts if not p.startswith("仓库结构速览:")]
        prompt = "\n\n".join(parts_no_map)
        if len(prompt) > _MAX_PROMPT_CHARS:
            prompt = prompt[:_MAX_PROMPT_CHARS]
    return prompt


def _child_env(role: str, *, effort: str | None = None, cli_info: HostCliInfo | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for drop in (
        "ELECTRON_RUN_AS_NODE", "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS",
        "NODE_V8_COVERAGE", "PYTHONSTARTUP", "PYTHONPATH", "ELECTRON_NO_ASAR",
    ):
        env.pop(drop, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["LANG"] = "C.UTF-8"
    env["LC_ALL"] = "C.UTF-8"
    env["NO_COLOR"] = "1"
    env["FORCE_COLOR"] = "0"
    env["TERM"] = "dumb"
    existing_opts = env.get("PYTEST_ADDOPTS", "").strip()
    if "-p no:xonsh" not in existing_opts:
        env["PYTEST_ADDOPTS"] = f"{existing_opts} -p no:xonsh".strip()

    if role == "kimicode":
        if effort:
            env["KIMI_MODEL_THINKING_EFFORT"] = effort
        else:
            env.pop("KIMI_MODEL_THINKING_EFFORT", None)
    elif role == "dsh":
        env["ELECTRON_RUN_AS_NODE"] = "1"
    elif role == "zcode":
        env["ELECTRON_RUN_AS_NODE"] = "1"
        env.pop("ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE", None)
        if cli_info and cli_info.extra.get("builtin"):
            env.setdefault("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE", cli_info.extra["builtin"])
    return env


def build_worker_argv(
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    model: str | None = None,
    effort: str | None = None,
    resume_session_id: str = "",
    timeout_seconds: int = 1200,
) -> list[str]:
    role = cli.role
    exe = cli.exe
    ws = str(workspace)

    if role == "codex":
        m_args: list[str] = []
        if model:
            m_args.extend(["-m", model])
        if effort:
            m_args.extend(["-c", f"model_reasoning_effort={effort}"])
        common_cfg = [
            "-c", 'windows.sandbox="mxc"',
            "-c", 'approval_policy="never"',
            "-c", "notify=[]",
            "-c", "sandbox_workspace_write.writable_roots=[]",
            "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
        ]
        if resume_session_id:
            return [
                exe, "exec", "resume", *m_args, "--json", "--skip-git-repo-check",
                "-c", 'sandbox_mode="workspace-write"', *common_cfg,
                resume_session_id, prompt,
            ]
        return [
            exe, "exec", *m_args, "--json", "-s", "workspace-write", "--skip-git-repo-check",
            *common_cfg, "-C", ws, prompt,
        ]

    if role == "antigravity":
        m_args = []
        if model:
            m_args.extend(["--model", model])
        if effort and not (model and _AGY_VARIANT_RE.search(model)):
            m_args.extend(["--effort", effort])
        argv = [
            exe, *m_args, "--print", prompt,
            "--dangerously-skip-permissions", "--disable-slash-commands",
            "--output-format", "stream-json",
            "--print-timeout", f"{max(60, int(timeout_seconds)) + 30}s",
        ]
        if resume_session_id:
            argv.extend(["--conversation", resume_session_id])
        argv.extend(["--add-dir", ws])
        return argv

    if role == "opencode":
        m_args = []
        if model:
            spec = f"{model}#{effort}" if effort and "#" not in model else model
            m_args.extend(["-m", spec])
        argv = [exe, "--standalone", "run", "--format", "json", *m_args]
        if resume_session_id:
            argv.extend(["--session", resume_session_id])
        argv.append(prompt)
        return argv

    if role == "kimicode":
        m_args = ["--model", model] if model else []
        argv = [exe, *m_args, "--prompt", prompt, "--output-format", "stream-json"]
        if resume_session_id:
            argv.extend(["--session", resume_session_id])
        argv.extend(["--add-dir", ws])
        return argv

    if role == "zcode":
        argv = [
            exe, cli.extra["cjs"], "-p", prompt, "--cwd", ws,
            "--mode", "guarded", "--output-format", "stream-json",
        ]
        if resume_session_id:
            argv.extend(["--resume", resume_session_id])
        return argv

    if role == "dsh":
        patch_args: list[str] = []
        if model or effort:
            prov, sep, mod = (model or "").partition("/")
            cfg: dict[str, Any] = {}
            if sep:
                cfg["provider"], cfg["model"] = prov, mod
            elif model:
                cfg["model"] = model
            if effort:
                cfg["reasoningEffort"] = effort
            if cfg:
                pf = Path(tempfile.gettempdir()) / f"teamup-dsh-patch-{os.getpid()}-{abs(hash((model, effort))) & 0xFFFF:04x}.json"
                pf.write_text(json.dumps([{"id": "agent-default-model", "config": cfg}]), encoding="utf-8")
                patch_args = ["--patch", str(pf)]
        argv = [
            exe, "--expose-internals", cli.extra["cli_js"],
            "--profile", "headless", *patch_args, "--json",
            "--permission-mode", "workspace-write", "--approval-policy", "never",
            "--add-dir", ws,
        ]
        if resume_session_id:
            argv.extend(["--session-id", resume_session_id])
        argv.append(prompt)
        return argv

    raise ValueError(f"unsupported_role: {role}")


def parse_jsonl_events(raw_stdout: bytes) -> list[dict[str, Any]]:
    text = raw_stdout.decode("utf-8", errors="replace")
    events: list[dict[str, Any]] = []
    # Split strictly on LF (\n), NOT str.splitlines(), because RFC 8259 JSON strings
    # may contain unescaped U+2028/U+2029 line/paragraph separators.
    for line in text.split("\n"):
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                events.append(obj)
        except ValueError:
            continue
    return events


def _is_terminal_worker_event(role: str, event: dict[str, Any]) -> bool:
    event_type = event.get("type")
    if role == "antigravity":
        result = event.get("result") if isinstance(event.get("result"), dict) else {}
        return event.get("event") == "result" and result.get("status") in ("SUCCESS", "FAILED", "ERROR")
    if role == "dsh":
        return event_type == "final" and bool(event.get("sessionId"))
    if role == "codex":
        return event_type == "turn.completed"
    if role == "opencode":
        if event_type in ("message.completed", "session.idle"):
            return True
        if event_type == "step_finish":
            part = event.get("part") if isinstance(event.get("part"), dict) else {}
            reason = str(part.get("reason") or event.get("reason") or "").lower()
            return reason not in ("tool-calls", "tool_calls", "length", "error", "cancelled")
        return False
    if role == "kimicode":
        return event_type == "session.resume_hint"
    if role == "zcode":
        return event_type == "result"
    return False


def _kimi_has_content(ev: dict[str, Any]) -> bool:
    raw_c = ev.get("content")
    if isinstance(raw_c, list):
        return any(isinstance(b, dict) and bool(str(b.get("text") or "").strip()) for b in raw_c)
    return bool(isinstance(raw_c, str) and raw_c.strip())


def _new_kimi_state() -> dict[str, Any]:
    return {
        "has_error": False,
        "has_valid_work": False,
        "open_ids": set(),
        "open_anon": 0,
        "completed": False,
        "sid": "",
    }


def _copy_kimi_state(state: dict[str, Any]) -> dict[str, Any]:
    return {**state, "open_ids": set(state["open_ids"])}


def _advance_kimi_state(state: dict[str, Any], ev: dict[str, Any]) -> None:
    ev_type = ev.get("type")
    if ev_type in ("error", "turn.failed") or ev.get("status") in ("failed", "FAILED", "error"):
        state["has_error"] = True
        state["completed"] = False
        return
    role_ev = ev.get("role")
    if role_ev == "assistant":
        state["completed"] = False
        tcs = ev.get("tool_calls") if isinstance(ev.get("tool_calls"), list) else []
        if tcs:
            for tc in tcs:
                tc_id = tc.get("id") if isinstance(tc, dict) else None
                if isinstance(tc_id, str) and tc_id:
                    state["open_ids"].add(tc_id)
                else:
                    state["open_anon"] += 1
        elif _kimi_has_content(ev):
            # Interim assistant text records work evidence but MUST NOT clear pending tool calls.
            state["has_valid_work"] = True
    elif role_ev == "tool":
        state["completed"] = False
        tc_id = ev.get("tool_call_id")
        if isinstance(tc_id, str) and tc_id in state["open_ids"]:
            state["open_ids"].discard(tc_id)
            state["has_valid_work"] = True
        elif state["open_anon"] > 0:
            state["open_anon"] -= 1
            state["has_valid_work"] = True
    elif ev_type == "session.resume_hint":
        state["sid"] = str(ev.get("session_id") or state["sid"])
        state["completed"] = bool(
            state["has_valid_work"]
            and not state["open_ids"]
            and state["open_anon"] == 0
            and not state["has_error"]
        )


def _new_opencode_state() -> dict[str, Any]:
    return {"has_error": False, "completed": False, "waiting_bg": False}


def _advance_opencode_state(state: dict[str, Any], ev: dict[str, Any]) -> None:
    t = ev.get("type")
    part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
    # 1. Explicit errors always take precedence.
    if t == "error" or ev.get("status") in ("failed", "FAILED", "error"):
        state["has_error"] = True
        state["completed"] = False
        state["waiting_bg"] = False
        return
    # 2. Explicit background wait revokes prior completion and marks waiting_bg.
    if t == "background_wait":
        state["completed"] = False
        state["waiting_bg"] = True
        return
    # 3. Explicit foreground activity revokes prior completion even if status=='completed'.
    if t in ("step_start", "tool_use", "text", "reasoning", "retry"):
        state["completed"] = False
        if t != "retry":
            state["waiting_bg"] = False
        return
    # 4. Step finish distinguishes error/cancelled, intermediate tool/length, and clean stop.
    if t == "step_finish":
        step_reason = str(part.get("reason") or ev.get("reason") or "").lower()
        state["waiting_bg"] = False
        if step_reason in ("error", "cancelled"):
            state["has_error"] = True
            state["completed"] = False
        elif step_reason in ("tool-calls", "tool_calls", "length"):
            state["completed"] = False
        else:
            state["completed"] = not state["has_error"]
        return
    # 5. Terminal idle/completed markers succeed only if no explicit error occurred.
    if t in ("message.completed", "session.idle") or ev.get("status") in ("completed", "SUCCESS"):
        state["waiting_bg"] = False
        state["completed"] = not state["has_error"]


def parse_worker_output(role: str, raw_stdout: bytes) -> tuple[bool, str, str, str]:
    """Return (completed_event_seen, session_id, actual_model, summary)."""
    events = parse_jsonl_events(raw_stdout)
    sid = ""
    model = ""
    summary = ""
    completed = False

    if role == "codex":
        has_error = False
        for ev in reversed(events):
            thread_obj = ev.get("thread") if isinstance(ev.get("thread"), dict) else {}
            if not sid:
                sid = str(ev.get("thread_id") or ev.get("session_id") or ev.get("sessionId") or thread_obj.get("id") or "")
            t = ev.get("type")
            if t in ("error", "turn.failed") or ev.get("status") in ("failed", "FAILED", "error"):
                has_error = True
            if t in ("turn.completed", "final"):
                completed = True
                if not model:
                    model = str(ev.get("actualModel") or ev.get("model") or "")
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            if not summary and item.get("type") in ("agent_message", "message"):
                summary = str(item.get("text") or item.get("content") or "")
        if has_error:
            completed = False

    elif role == "antigravity":
        for ev in reversed(events):
            res = ev.get("result") if ev.get("event") == "result" and isinstance(ev.get("result"), dict) else ev
            st = res.get("status")
            if st in ("FAILED", "ERROR", "failed", "error"):
                completed = False
                break
            if st == "SUCCESS":
                completed = True
                if not sid:
                    sid = str(res.get("conversation_id") or "")
                if not model:
                    model = str(res.get("actualModel") or res.get("model") or "")
                if not summary:
                    summary = str(res.get("response") or res.get("result") or res.get("text") or res.get("message") or "")
                break

    elif role == "opencode":
        text_chunks: list[str] = []
        op_state = _new_opencode_state()
        for ev in events:
            t = ev.get("type")
            props = ev.get("properties") if isinstance(ev.get("properties"), dict) else {}
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            _advance_opencode_state(op_state, ev)
            cand_sid = ev.get("sessionID") or ev.get("session_id") or props.get("sessionID") or part.get("sessionID")
            if cand_sid:
                sid = str(cand_sid)
            if t == "message.updated" and isinstance(props.get("info"), dict) and props["info"].get("role") == "assistant":
                pid = props["info"].get("providerID") or ""
                mid = props["info"].get("modelID") or ""
                if mid:
                    model = f"{pid}/{mid}" if pid else str(mid)
            if t == "text" and isinstance(part.get("text"), str):
                text_chunks.append(part["text"])
        completed = bool(op_state["completed"] and not op_state["has_error"])
        if text_chunks:
            summary = "\n".join(text_chunks[-3:])

    elif role == "kimicode":
        k_state = _new_kimi_state()
        for ev in events:
            _advance_kimi_state(k_state, ev)
        sid = str(k_state["sid"] or sid)
        completed = bool(k_state["completed"] and not k_state["has_error"])
        if completed:
            for ev in reversed(events):
                if ev.get("role") == "assistant" and _kimi_has_content(ev) and (not ev.get("tool_calls") or not summary):
                    if not model:
                        model = str(ev.get("actualModel") or ev.get("model") or "")
                    raw_c = ev.get("content")
                    text_c = (
                        "\n".join(str(b.get("text") or "") for b in raw_c if isinstance(b, dict) and b.get("text"))
                        if isinstance(raw_c, list)
                        else str(raw_c)
                    )
                    if text_c:
                        summary = text_c
                        if not ev.get("tool_calls"):
                            break

    elif role == "dsh":
        for ev in reversed(events):
            if ev.get("type") in ("error", "turn.failed") or ev.get("status") in ("failed", "FAILED", "error"):
                completed = False
                break
            if ev.get("type") == "final":
                rk = (ev.get("reason") or {}).get("kind") if isinstance(ev.get("reason"), dict) else ""
                if rk == "completed" and ev.get("sessionId"):
                    completed = True
                    sid = str(ev["sessionId"])
                    model = str(ev.get("actualModel") or ev.get("model") or "")
                    summary = str(ev.get("result") or ev.get("response") or ev.get("text") or "")
                break

    elif role == "zcode":
        for ev in reversed(events):
            if ev.get("type") in ("error", "turn.failed") or ev.get("is_error") or ev.get("error"):
                completed = False
                break
            if ev.get("type") == "result":
                proj = ev.get("projection") if isinstance(ev.get("projection"), dict) else {}
                if (
                    ev.get("status") not in ("failed", "cancelled")
                    and proj.get("status") not in ("failed", "cancelled")
                    and isinstance(ev.get("response"), str)
                ):
                    completed = True
                    sid = str(ev.get("sessionId") or "")
                    model = str(ev.get("actualModel") or ev.get("model") or "")
                    summary = ev["response"]
                break

    return completed, sid, model, summary


def _fit_win32_cmdline(
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    model: str | None,
    effort: str | None,
    resume_session_id: str,
    timeout_seconds: int = 1200,
) -> list[str]:
    argv = build_worker_argv(
        cli, workspace=workspace, prompt=prompt,
        model=model, effort=effort, resume_session_id=resume_session_id,
        timeout_seconds=timeout_seconds,
    )
    if os.name != "nt" or len(subprocess.list2cmdline(argv)) <= 30_000:
        return argv
    lo, hi = 1000, len(prompt)
    best = argv
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = build_worker_argv(
            cli, workspace=workspace, prompt=prompt[:mid],
            model=model, effort=effort, resume_session_id=resume_session_id,
            timeout_seconds=timeout_seconds,
        )
        if len(subprocess.list2cmdline(cand)) <= 30_000:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def clean_worker_summary(raw: str, max_chars: int = 500) -> str:
    """Remove model reasoning artifacts and return a bounded delivery summary."""
    if not raw:
        return ""
    text = raw
    if "\n" not in text and "\r" not in text:
        text = re.sub(
            r"(?<![A-Za-z]:)\\n(?![A-Za-z0-9_.-]+(?:[\\/]|[.](?:py|ts|tsx|js|jsx|json|md|txt|ps1|yaml|yml|css|html|exe|dll)\b))",
            "\n",
            text,
        )
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(?is)<think\b[^>]*>.*?</think\s*>", "", text)
    text = re.sub(r"(?is)^.*?</think\s*>", "", text)
    text = re.sub(r"(?is)<think\b[^>]*>.*$", "", text).strip()

    # Drop CLI harness noise lines (e.g. ZCode built-in skip spam or raw JSON tool_call/tool_result envelopes)
    filtered_lines: list[str] = []
    for ln in text.split("\n"):
        stripped = ln.strip()
        if re.fullmatch(r"ZCode Built-in skipped\s*\([^)]*\)", stripped, flags=re.I):
            continue
        if stripped.startswith("{") and any(
            tok in stripped for tok in ('"type":"tool_result"', '"type":"tool_call"', '"type": "tool_result"', '"type": "tool_call"', '"role":"tool"', '"role": "tool"')
        ):
            continue
        filtered_lines.append(ln)
    text = "\n".join(filtered_lines).strip()

    # Remove reasoning only when a later Chinese or structured delivery makes
    # the boundary clear. Lowercase alone is not evidence of internal reasoning.
    paragraphs = re.split(r"\n[ \t]*\n+", text)
    while len(paragraphs) > 1:
        has_delivery = any(
            re.search(r"[\u3400-\u9fff]", paragraph) or re.match(
                r"(?i)(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|summary\s*:|result\s*:|changes\s*:|tests\s*:)",
                paragraph.strip(),
            )
            for paragraph in paragraphs[1:]
        )
        if not has_delivery:
            break
        prefix = paragraphs[0].strip()
        ascii_only = not re.search(r"[^\x00-\x7f]", prefix)
        fragment_start = re.match(r"(?:[.,;:!?)\]}]|[a-z]\b)", prefix) and re.search(
            r"(?i)\b(?:final\s+(?:response|answer)|should|need|must|thinking|reasoning|"
            r"analy(?:sis|ze|zing)|verify|make sure|provide)\b",
            prefix,
        )
        deliberation = re.match(
            r"(?i)(?:(?:i|we)\s+(?:need|should|must)\s+to\b|"
            r"(?:i|we)\s+(?:need|should|must)\b|"
            r"(?:i|we)\s+(?:have|am|are)\s+(?:to|going\s+to)\b|"
            r"(?:i|we)'(?:ll|re)\b|let(?:'s| us)\b|now,\s+let(?:'s| us)\b)",
            prefix,
        )
        if not ascii_only or not (fragment_start or deliberation):
            break
        paragraphs.pop(0)
    text = "\n\n".join(paragraphs)

    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    limit = max(0, int(max_chars))
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[:limit - 3].rstrip() + "..."


def run_worker_cli(
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    timeout_seconds: int = 1200,
    model: str | None = None,
    effort: str | None = None,
    resume_session_id: str = "",
    on_pid: Callable[[int], None] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> WorkerRunOutcome:
    if not cli.configured or not cli.exe:
        return WorkerRunOutcome(completed=False, reason_code="headless_launch_failed")

    argv = _fit_win32_cmdline(
        cli,
        workspace=workspace,
        prompt=prompt,
        model=model,
        effort=effort,
        resume_session_id=resume_session_id,
        timeout_seconds=timeout_seconds,
    )
    env = _child_env(cli.role, effort=effort, cli_info=cli)
    out_limit = 64 * 1024 * 1024 if cli.role in ("antigravity", "kimicode", "zcode") else 8 * 1024 * 1024
    started = time.monotonic()
    last_stats = {"cpu": 0.0, "bytes": 0, "fs": 0}
    pid_reported = {"done": False}
    early_done_at: list[float | None] = [None]
    early_done_provisional = [False]
    early_stop_requested = {"done": False}
    waiting_bg = [False]
    kimi_state = _new_kimi_state()
    opencode_state = _new_opencode_state()
    partial_line = [""]
    discarding_oversized = [False]
    max_partial_chars = 2 * 1024 * 1024

    def _inspect_jsonl_candidate(raw_line: str, *, provisional: bool = False) -> tuple[bool, bool]:
        """Inspect one JSONL candidate line; return (stop_scanning, is_terminal).

        Provisional (un-newlined) lines NEVER mutate persistent state machines so an
        invalidated prefix can never leave irreversible side effects like has_error=True.
        """
        if len(raw_line) > max_partial_chars:
            return False, False
        candidate = raw_line.strip()
        if not candidate.startswith("{"):
            return False, False
        try:
            event = json.loads(candidate)
        except ValueError:
            return False, False
        if not isinstance(event, dict):
            return False, False
        ev_type = event.get("type")
        if cli.role == "opencode":
            target_state = dict(opencode_state) if provisional else opencode_state
            _advance_opencode_state(target_state, event)
            if not provisional:
                waiting_bg[0] = bool(target_state["waiting_bg"])
            is_term = bool(target_state["completed"] and not target_state["has_error"])
            if not is_term:
                if not provisional:
                    early_done_at[0] = None
                    early_done_provisional[0] = False
                return False, False
        elif cli.role == "kimicode":
            target_state = _copy_kimi_state(kimi_state) if provisional else kimi_state
            _advance_kimi_state(target_state, event)
            is_complete = bool(target_state["completed"] and not target_state["has_error"])
            if not is_complete:
                if not provisional:
                    early_done_at[0] = None
                    early_done_provisional[0] = False
                return False, False
            is_term = ev_type == "session.resume_hint"
            if not is_term:
                # Neutral trailing event (e.g. session.closed) preserves an already-armed timer.
                return False, False
        else:
            if cli.role == "zcode" and not provisional:
                proj = event.get("projection") if isinstance(event.get("projection"), dict) else {}
                payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
                if (
                    ev_type in ("result", "turn.started", "model.streaming", "tool.updated", "message.upserted", "part.started", "part.delta", "part.upserted")
                    or payload.get("type") == "model_request_started"
                    or proj.get("status") not in (None, "", "idle")
                ):
                    waiting_bg[0] = False
                elif ev_type == "turn.completed" or (
                    ev_type == "session.updated"
                    and ((payload.get("taskId") and payload.get("status") == "running") or proj.get("status") == "idle")
                ):
                    waiting_bg[0] = True
            is_term = _is_terminal_worker_event(cli.role, event)
        if is_term:
            if early_done_at[0] is None:
                early_done_at[0] = time.monotonic()
                early_done_provisional[0] = provisional
            elif not provisional:
                early_done_provisional[0] = False
            waiting_bg[0] = False
            return (cli.role not in ("opencode", "kimicode") and not early_done_provisional[0]), True
        return False, False

    def _output_cb(label: str, chunk: bytes) -> None:
        if label != "stdout":
            return
        if early_done_at[0] is not None and not early_done_provisional[0] and cli.role not in ("opencode", "kimicode"):
            return
        decoded = chunk.decode("utf-8", errors="replace")
        if discarding_oversized[0]:
            nl_idx = decoded.find("\n")
            if nl_idx < 0:
                return
            decoded = decoded[nl_idx + 1:]
            discarding_oversized[0] = False
        text = partial_line[0] + decoded
        lines = text.split("\n")
        rem = lines.pop()
        if len(rem) > max_partial_chars:
            partial_line[0] = ""
            discarding_oversized[0] = True
            if early_done_provisional[0]:
                early_done_at[0] = None
                early_done_provisional[0] = False
        else:
            partial_line[0] = rem
        for idx, line in enumerate(lines):
            was_provisional = idx == 0 and early_done_provisional[0]
            stop_scan, is_term = _inspect_jsonl_candidate(line, provisional=False)
            if was_provisional and not is_term:
                early_done_at[0] = None
                early_done_provisional[0] = False
            if stop_scan:
                return
        if not discarding_oversized[0]:
            rem_stripped = partial_line[0].strip()
            if rem_stripped.startswith("{") and rem_stripped.endswith("}"):
                _, is_term = _inspect_jsonl_candidate(rem_stripped, provisional=True)
                if early_done_provisional[0] and not is_term:
                    early_done_at[0] = None
                    early_done_provisional[0] = False
            elif early_done_provisional[0]:
                early_done_at[0] = None
                early_done_provisional[0] = False

    def _cancelled() -> bool:
        if cancel_check and cancel_check():
            return True
        done_at = early_done_at[0]
        if done_at is not None and time.monotonic() - done_at >= 5.0:
            early_stop_requested["done"] = True
            return True
        return False

    def _progress_cb(info: dict[str, Any]) -> None:
        if on_pid and info.get("pid") and not pid_reported["done"]:
            pid_reported["done"] = True
            try:
                on_pid(int(info["pid"]))
            except Exception:
                pass
        last_stats["cpu"] = round(float(info.get("cpuSeconds") or last_stats["cpu"]), 1)
        last_stats["bytes"] = int(info.get("outputBytes") or last_stats["bytes"])
        last_stats["fs"] = int(info.get("fsChanges") or last_stats["fs"])
        if on_progress:
            on_progress({
                "elapsedSec": round(time.monotonic() - started, 1),
                "cpuSeconds": last_stats["cpu"],
                "outputBytes": last_stats["bytes"],
                "fsChanges": last_stats["fs"],
                "lastActivityAt": info.get("lastActivityAt"),
                "lastTool": info.get("lastTool") or "",
            })

    res = run_headless_process(
        argv,
        workspace,
        timeout=max(60, int(timeout_seconds)),
        stall_timeout=480 if cli.role == "dsh" else 300,
        no_fs_change_timeout=None,  # Never kill active readers with 0 fs changes
        output_limit=out_limit,
        env=env,
        use_default_desktop=(cli.role == "codex"),
        ignore_stderr_activity=(cli.role != "kimicode"),
        is_waiting_background=lambda: waiting_bg[0],
        on_output=_output_cb,
        on_progress=_progress_cb,
        cancelled=_cancelled,
    )

    early_stopped = res.status == "cancelled" and early_stop_requested["done"]
    status = "exited" if early_stopped else res.status
    exit_code = 0 if early_stopped else res.exit_code
    elapsed = round(time.monotonic() - started, 1)
    stdout_bytes = res.stdout or b""
    stderr_bytes = res.stderr or b""
    out_bytes = max(last_stats["bytes"], len(stdout_bytes) + len(stderr_bytes))
    # Redact wider 16 KiB window BEFORE slicing final 3072 chars so secrets straddling the boundary are still redacted
    stdout_tail = redact_secrets_only(stdout_bytes[-16384:].decode("utf-8", errors="replace"))[-3072:] if stdout_bytes else ""
    stderr_tail = redact_secrets_only(stderr_bytes[-16384:].decode("utf-8", errors="replace"))[-3072:] if stderr_bytes else ""
    parsed_ok, sid, actual_model, raw_summary = parse_worker_output(cli.role, stdout_bytes)
    if not actual_model and model and cli.role != "zcode":
        actual_model = str(model).strip()
    summary = clean_worker_summary(redact_secrets_only(raw_summary)) if raw_summary else ""

    if status == "cancelled":
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="task_cancelled",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )
    if status in ("timeout", "timed_out"):
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_timed_out",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )
    if status == "stalled":
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_stalled",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )
    if status == "output_limit":
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_output_limit",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )
    if status != "exited":
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_launch_failed",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )

    combined_low = (stdout_tail + "\n" + stderr_tail).lower()
    if exit_code != 0:
        if "permission denied" in combined_low or "tool call denied" in combined_low:
            rc = "headless_tool_permission_denied"
        elif "windows-acl workspace grant failed" in combined_low or ("mxc" in combined_low and "0xc0000142" in combined_low):
            rc = "headless_sandbox_failed"
        else:
            rc = f"headless_cli_exit_{exit_code}" if (exit_code or 0) > 0 else "headless_cli_failed"
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code=rc,
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )

    # Check if structured JSONL output explicitly reported a failure despite exit code 0
    raw_events = parse_jsonl_events(stdout_bytes)
    if (raw_events or early_stopped) and not parsed_ok:
        return WorkerRunOutcome(
            completed=False, exit_code=0, reason_code="headless_cli_failed",
            session_id=sid, actual_model=actual_model,
            summary=summary or clean_worker_summary(stdout_tail[-400:]),
            parsed_completed=False,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
            early_stopped=early_stopped,
        )

    return WorkerRunOutcome(
        completed=True, exit_code=0, reason_code="completed",
        session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
        elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
        fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        early_stopped=early_stopped,
    )
