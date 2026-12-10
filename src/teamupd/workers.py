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
    for line in text.splitlines():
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
        has_error = False
        for ev in events:
            t = ev.get("type")
            props = ev.get("properties") if isinstance(ev.get("properties"), dict) else {}
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            if t == "error" or ev.get("status") in ("failed", "FAILED", "error"):
                has_error = True
            if t in ("message.completed", "session.idle") or ev.get("status") in ("completed", "SUCCESS"):
                completed = True
            elif t == "background_wait":
                completed = False
            elif t == "step_finish":
                step_reason = str(part.get("reason") or ev.get("reason") or "").lower()
                # Intermediate tool-call steps emit reason="tool-calls"; do not treat them as turn completion
                if step_reason not in ("tool-calls", "tool_calls", "length", "error", "cancelled"):
                    completed = True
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
        if has_error:
            completed = False
        if text_chunks:
            summary = "\n".join(text_chunks[-3:])

    elif role == "kimicode":
        if events and events[-1].get("type") == "session.resume_hint":
            sid = str(events[-1].get("session_id") or "")
            for ev in reversed(events):
                if ev.get("role") == "assistant" and not ev.get("tool_calls") and ev.get("content"):
                    completed = True
                    model = str(ev.get("actualModel") or ev.get("model") or model)
                    raw_c = ev.get("content")
                    if isinstance(raw_c, list):
                        summary = "\n".join(
                            str(b.get("text") or "") for b in raw_c if isinstance(b, dict) and b.get("text")
                        )
                    else:
                        summary = str(raw_c)
                    break

    elif role == "dsh":
        if events and events[-1].get("type") == "final":
            last = events[-1]
            rk = (last.get("reason") or {}).get("kind") if isinstance(last.get("reason"), dict) else ""
            if rk == "completed" and last.get("sessionId"):
                completed = True
                sid = str(last["sessionId"])
                model = str(last.get("actualModel") or last.get("model") or "")
                summary = str(last.get("result") or last.get("response") or last.get("text") or "")

    elif role == "zcode":
        if events and events[-1].get("type") == "result":
            last = events[-1]
            proj = last.get("projection") if isinstance(last.get("projection"), dict) else {}
            if (not last.get("is_error") and not last.get("error")
                    and last.get("status") not in ("failed", "cancelled")
                    and proj.get("status") not in ("failed", "cancelled")
                    and isinstance(last.get("response"), str)):
                completed = True
                sid = str(last.get("sessionId") or "")
                model = str(last.get("actualModel") or last.get("model") or "")
                summary = last["response"]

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
    early_stop_requested = {"done": False}
    partial_line = [""]

    def _output_cb(label: str, chunk: bytes) -> None:
        if label != "stdout":
            return
        if early_done_at[0] is not None and cli.role != "opencode":
            return
        text = partial_line[0] + chunk.decode("utf-8", errors="replace")
        lines = text.split("\n")
        partial_line[0] = lines.pop()[-16 * 1024:]
        for line in lines:
            candidate = line.strip()
            if not candidate.startswith("{"):
                continue
            try:
                event = json.loads(candidate)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if cli.role == "opencode" and event.get("type") == "background_wait":
                early_done_at[0] = None
                continue
            if early_done_at[0] is None and _is_terminal_worker_event(cli.role, event):
                early_done_at[0] = time.monotonic()
                if cli.role != "opencode":
                    break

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
    if raw_events and not parsed_ok:
        return WorkerRunOutcome(
            completed=False, exit_code=0, reason_code="headless_cli_failed",
            session_id=sid, actual_model=actual_model,
            summary=summary or clean_worker_summary(stdout_tail[-400:]),
            parsed_completed=False,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )

    return WorkerRunOutcome(
        completed=True, exit_code=0, reason_code="completed",
        session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=True,
        elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
        fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
    )
