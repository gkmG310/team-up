"""Pluggable CLI discovery, argv builder, JSONL parsers, and runner backed by `teamupd.adapters`."""
from __future__ import annotations

import codecs
from collections import deque
from dataclasses import dataclass, field
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable
import uuid

from trisession.headless_job import JobDrainUnverified, JobLaunchUnstarted, run_headless_process
from trisession.readable_diff import (
    _NUMERIC_TOKEN_METRIC_KEYS,
    _PEM_BEGIN_RE,
    _PEM_END_RE,
    _SENSITIVE_KEY_RE,
    redact_secrets_only,
)
from trisession.repo_map import build_repo_map_summary

from .runtime import safe_remove_tree_no_follow

from .adapters import (
    HostCliInfo,
    UsageRecord,
    build_base_child_env,
    classify_tool_activity,
    codex_package_sort_key,
    compact_activity_text,
    discover_codex_exe,
    extract_safe_cmd_program,
    extract_usage_from_jsonl_events,
    get_registry,
    parse_jsonl_events,
)
from .adapters.kimicode import (
    advance_kimi_state as _advance_kimi_state,
    copy_kimi_state as _copy_kimi_state,
    new_kimi_state as _new_kimi_state,
)
from .adapters.opencode import (
    advance_opencode_state as _advance_opencode_state,
    new_opencode_state as _new_opencode_state,
)

_MAX_PROMPT_CHARS = 28_000
_codex_package_sort_key = codex_package_sort_key
_discover_codex_exe = discover_codex_exe
_extract_safe_cmd_program = extract_safe_cmd_program
_compact_activity_text = compact_activity_text
_classify_tool_activity = classify_tool_activity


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
    forward_bytes: int = 0
    attempted_forward_bytes: int = 0
    transmitted_prompt: str = ""
    transmitted_mention_ids: list[int] | None = None
    usage_records: list[UsageRecord] = field(default_factory=list)


class PromptBudgetExceededError(ValueError):
    """Raised when mandatory prompt inputs (confirmed decisions / hard constraints / artifactSpec) cannot fit without truncation."""


@dataclass(frozen=True)
class PromptSections:
    """Structured prompt representation so neither `_MAX_PROMPT_CHARS` nor Win32 30k cmdline trimming
    ever reverse-parses blank lines, drops mandatory constraints/decisions/specs, or half-slices a mention."""
    header: str
    summary_prefix: str
    summary_body: str
    mandatory_blocks: tuple[str, ...] = ()
    optional_blocks: tuple[str, ...] = ()
    mention_header: str = ""
    mention_items: tuple[tuple[int, str], ...] = ()

    def render(
        self,
        *,
        summary_body: str | None = None,
        optional_blocks: tuple[str, ...] | list[str] | None = None,
        mention_items: tuple[tuple[int, str], ...] | list[tuple[int, str]] | None = None,
    ) -> str:
        eff_summary = self.summary_body if summary_body is None else summary_body
        eff_opt = self.optional_blocks if optional_blocks is None else optional_blocks
        eff_mentions = self.mention_items if mention_items is None else mention_items
        parts: list[str] = []
        if self.header:
            parts.append(self.header)
        if self.summary_prefix or eff_summary:
            parts.append(f"{self.summary_prefix}{eff_summary}")
        for blk in self.mandatory_blocks:
            if blk:
                parts.append(blk)
        if eff_mentions:
            m_lines = "\n".join(f"- {str(entry).strip()}" for _, entry in eff_mentions if str(entry).strip())
            if m_lines:
                hdr = self.mention_header or "定向 @追问（已在安全边界送达，仍须遵守全部硬性约束）:"
                parts.append(f"{hdr}\n{m_lines}")
        for blk in eff_opt:
            if blk:
                parts.append(blk)
        return "\n\n".join(parts)


def filter_transmitted_mention_ids(
    transmitted_prompt: str,
    mention_entries: list[tuple[int, str]],
) -> list[int]:
    """Return ONLY the mention IDs whose full packed entry text survived intact in `transmitted_prompt`."""
    if not transmitted_prompt or not mention_entries:
        return []
    return [mid for mid, entry in mention_entries if entry and entry in transmitted_prompt]


def pack_targeted_mentions(
    messages: list[dict[str, Any]],
    *,
    max_items: int = 10,
    max_total_chars: int = 3000,
) -> tuple[list[str], list[int]]:
    """Pack queued `@mention` messages ONLY when each message fits in FULL; skip oversized items without starving later short messages."""
    lines: list[str] = []
    included_ids: list[int] = []
    used_chars = 0
    for m in messages:
        if len(included_ids) >= max_items:
            break
        mid = m.get("messageId") or m.get("id")
        body = str(m.get("body") or "").strip()
        if not body or not isinstance(mid, int) or mid <= 0:
            continue
        entry = f"[#{mid}] {body}"
        sep_len = 3 if lines else 2  # "- " + optional "\n"
        if used_chars + len(entry) + sep_len > max_total_chars:
            # P2-2: Skip oversized single message instead of starving subsequent shorter messages (never slice mid-message!)
            continue
        lines.append(entry)
        included_ids.append(mid)
        used_chars += len(entry) + sep_len
    return lines, included_ids


def discover_host_clis() -> dict[str, HostCliInfo]:
    """Discover all built-in and user-configured CLI adapters via the active `AdapterRegistry`."""
    return get_registry().discover_all()


def build_worker_prompt_sections(
    *,
    task_ref: str,
    card_id: str,
    card_title: str,
    card_summary: str,
    workspace: Path,
    exclusive_paths: list[str],
    verify_commands: list[Any],
    rework_feedback: str = "",
    targeted_mentions: list[str] | None = None,
    targeted_mention_entries: list[tuple[int, str]] | None = None,
    confirmed_decisions: list[dict[str, Any]] | None = None,
    repo_map_file: Path | None = None,
) -> PromptSections:
    has_repo_map_file = bool(repo_map_file and Path(repo_map_file).is_file())
    repo_map = ""
    if not has_repo_map_file:
        try:
            repo_map = build_repo_map_summary(workspace, exclusive_paths)
        except Exception:
            repo_map = ""

    header = (
        f"任务: {task_ref} / 卡片: {card_id} — {card_title}\n"
        f"工作目录: {workspace}"
    )
    mandatory: list[str] = [
        "批准修改路径（严格禁止修改此范围之外的任何文件）:\n- " + "\n- ".join(exclusive_paths),
        "硬性约束:\n"
        "1. 直接落盘代码改动，非交互执行，不要提问澄清。\n"
        "2. 禁止执行 git commit / git push，也禁止修改批准路径之外的文件。\n"
        "3. 当前为 Team Up 无头单卡 Worker 批处理模式：严格禁止派生子 Agent，也禁止在单卡内发起多 Agent 对抗性审查（整批合入后由主控端统一执行全局对抗性审查）。\n"
        "4. 落盘后运行本卡验收门禁命令确认通过，随即输出简洁改动摘要并立即结束，不要做额外发散审查。",
    ]
    if confirmed_decisions:
        dec_lines = "\n".join(
            f"- [{d.get('decisionId')}] {d.get('title')}: 选择 {d.get('selectedLabel') or d.get('selectedOption')} (id={d.get('selectedOption')}, v{d.get('issueVersion')})"
            + (f" — {d.get('note')}" if d.get("note") else "")
            for d in confirmed_decisions
        )
        if dec_lines:
            mandatory.append(f"已拍板决定（必须严格遵守）:\n{dec_lines}")
    if verify_commands:
        cmds_txt = "\n".join(f"- {c}" for c in verify_commands)
        mandatory.append(f"验收门禁命令（落盘后系统将自动运行）:\n{cmds_txt}")

    mention_items: list[tuple[int, str]] = []
    if targeted_mention_entries:
        mention_items = [(int(mid), str(txt).strip()) for mid, txt in targeted_mention_entries if str(txt).strip()]
    elif targeted_mentions:
        mention_items = [(-1 - idx, str(m).strip()) for idx, m in enumerate(targeted_mentions) if str(m).strip()]

    # Order optional blocks from MOST valuable to LEAST valuable so we drop least-valuable (repo_map) first!
    optional: list[str] = []
    if rework_feedback:
        optional.append(f"上轮失败反馈与修复建议:\n{rework_feedback[:6000]}")
    if has_repo_map_file:
        optional.append("仓库结构速览: 已生成只读文件 `.teamup/repo-map.md`（优先读取该文件了解目录骨架、入口与目标符号，严禁修改）。")
    elif repo_map:
        optional.append(f"仓库结构速览:\n{repo_map}")

    return PromptSections(
        header=header,
        summary_prefix="执行要求:\n",
        summary_body=str(card_summary or ""),
        mandatory_blocks=tuple(mandatory),
        optional_blocks=tuple(optional),
        mention_header="定向 @追问（已在安全边界送达，仍须遵守全部硬性约束与批准写域）:",
        mention_items=tuple(mention_items),
    )


def build_non_code_prompt_sections(
    *,
    task_ref: str,
    card_id: str,
    card_title: str,
    card_summary: str,
    workspace: Path,
    artifact_type: str,
    artifact_spec: dict[str, Any] | None = None,
    confirmed_decisions: list[dict[str, Any]] | None = None,
    targeted_mention_entries: list[tuple[int, str]] | None = None,
) -> PromptSections:
    ws_display = _format_prompt_path(workspace)
    if artifact_type in ("consult", "research"):
        mode_note = f"{artifact_type}（只读分析/审查模式：禁止修改仓库文件或执行 git 写操作；允许只读读取与只读 git 查询）"
    else:
        mode_note = f"{artifact_type}（非代码写仓模式，禁止执行 git 写操作）"
    header = (
        f"任务: {task_ref} / 卡片: {card_id} — {card_title}\n"
        f"产物类型: {mode_note}\n"
        f"目标仓库路径: {ws_display}"
    )
    mandatory: list[str] = [
        "硬性约束:\n"
        "1. 首句给出明确结论，补充可验证依据或引用来源。\n"
        "2. 若缺少所需工具、材料或权限，请明确说明缺失项，禁止虚报成功。",
    ]
    if confirmed_decisions:
        dec_lines = "\n".join(
            f"- [{d.get('decisionId')}] {d.get('title')}: 选择 {d.get('selectedLabel') or d.get('selectedOption')} (id={d.get('selectedOption')}, v{d.get('issueVersion')})"
            + (f" — {d.get('note')}" if d.get("note") else "")
            for d in confirmed_decisions
        )
        if dec_lines:
            mandatory.append(f"[已拍板决定（必须严格遵守）]\n{dec_lines}")
    if isinstance(artifact_spec, dict) and artifact_spec:
        mandatory.append(f"[产物验收规格]\n{json.dumps(artifact_spec, ensure_ascii=False)}")
    mention_items = [
        (int(mid), str(txt).strip())
        for mid, txt in (targeted_mention_entries or [])
        if str(txt).strip()
    ]
    return PromptSections(
        header=header,
        summary_prefix="执行要求:\n",
        summary_body=str(card_summary or ""),
        mandatory_blocks=tuple(mandatory),
        optional_blocks=(),
        mention_header="[定向 @追问（已在安全边界送达，仍须遵守全部硬性约束）]",
        mention_items=tuple(mention_items),
    )


def _fit_sections_to_budget(
    sections: PromptSections,
    fits_fn: Callable[[str], bool],
) -> tuple[str, list[int]]:
    """Deterministically fit structured `PromptSections` into `fits_fn`:
    1. Keep ALL mandatory blocks intact (fail closed with `PromptBudgetExceededError` if mandatory alone fails).
    2. Drop optional blocks from tail first (repo_map -> rework_feedback).
    3. Keep mentions atomic (whole-message or skip — NEVER slice inside a mention!).
    4. Trim `summary_body` via binary search ONLY when needed.
    """
    # Fast path: everything fits untouched!
    full_text = sections.render()
    if fits_fn(full_text):
        return full_text, [mid for mid, _ in sections.mention_items if mid > 0]

    # Step 1: Drop optional blocks one by one from tail (least valuable first)
    opt_list = list(sections.optional_blocks)
    while opt_list:
        opt_list.pop()
        cand = sections.render(optional_blocks=opt_list)
        if fits_fn(cand):
            return cand, [mid for mid, _ in sections.mention_items if mid > 0]

    # Mandatory baseline check (header + mandatory_blocks + empty summary, 0 optional, 0 mentions)
    mandatory_only = sections.render(summary_body="", optional_blocks=(), mention_items=())
    if not fits_fn(mandatory_only):
        raise PromptBudgetExceededError("必传硬性约束、已拍板决定或产物规格超出提示词/命令行上限，拒绝静默截断")

    # Step 2: Pack mentions atomically (whole message or skip, NEVER half-truncate a mention!)
    # Reserve at least min(len(summary_body), 64) chars for summary when summary is non-empty, if possible.
    min_sum = sections.summary_body[:64] if sections.summary_body else ""
    if min_sum and not fits_fn(sections.render(summary_body=min_sum, optional_blocks=(), mention_items=())):
        min_sum = ""

    packed_mentions: list[tuple[int, str]] = []
    for item in sections.mention_items:
        trial_mentions = [*packed_mentions, item]
        if fits_fn(sections.render(summary_body=min_sum, optional_blocks=(), mention_items=trial_mentions)):
            packed_mentions.append(item)

    # Step 3: Binary-search largest prefix of `summary_body` that fits alongside ALL mandatory blocks + packed atomic mentions!
    raw_sum = sections.summary_body
    lo, hi = 0, len(raw_sum)
    best_text = sections.render(summary_body="", optional_blocks=(), mention_items=packed_mentions)
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = sections.render(summary_body=raw_sum[:mid], optional_blocks=(), mention_items=packed_mentions)
        if fits_fn(cand):
            best_text = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best_text, [mid for mid, _ in packed_mentions if mid > 0]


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
    targeted_mentions: list[str] | None = None,
    confirmed_decisions: list[dict[str, Any]] | None = None,
    repo_map_file: Path | None = None,
) -> str:
    sections = build_worker_prompt_sections(
        task_ref=task_ref,
        card_id=card_id,
        card_title=card_title,
        card_summary=card_summary,
        workspace=workspace,
        exclusive_paths=exclusive_paths,
        verify_commands=verify_commands,
        rework_feedback=rework_feedback,
        targeted_mentions=targeted_mentions,
        confirmed_decisions=confirmed_decisions,
        repo_map_file=repo_map_file,
    )
    prompt, _ = _fit_sections_to_budget(sections, lambda txt: len(txt) <= _MAX_PROMPT_CHARS)
    return prompt


def _child_env(role: str, *, effort: str | None = None, cli_info: HostCliInfo | None = None) -> dict[str, str]:
    base = build_base_child_env()
    adapter = get_registry().get(role)
    if adapter is not None:
        return adapter.build_env(base, effort=effort, cli_info=cli_info)
    return base


def _call_adapter_build_argv(
    adapter: Any,
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    model: str | None = None,
    effort: str | None = None,
    resume_session_id: str = "",
    timeout_seconds: int = 1200,
    read_only: bool = False,
) -> list[str]:
    kwargs: dict[str, Any] = {
        "workspace": workspace,
        "prompt": prompt,
        "model": model,
        "effort": effort,
        "resume_session_id": resume_session_id,
        "timeout_seconds": timeout_seconds,
    }
    try:
        params = inspect.signature(adapter.build_argv).parameters
        if "read_only" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs["read_only"] = bool(read_only)
    except (TypeError, ValueError):
        pass
    return adapter.build_argv(cli, **kwargs)


_SPECIAL_PATH_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _is_win32_cmdline_platform() -> bool:
    return os.name == "nt"


def _format_prompt_path(raw: Path | str) -> str:
    """Render a path safely on a single prompt line; reversible ASCII JSON-escaped for control/line-break chars."""
    text = str(raw)
    if _SPECIAL_PATH_CHAR_RE.search(text):
        return json.dumps(text, ensure_ascii=True).replace("\x7f", "\\u007f")
    return text


def _win32_cmdline_utf16_units(argv: list[str]) -> int:
    """Return Windows CreateProcessW UTF-16 code unit count (supplementary plane chars count as 2)."""
    return len(subprocess.list2cmdline(argv).encode("utf-16-le", errors="surrogatepass")) // 2


def _build_isolated_cwd_anchor(workspace: Path) -> str:
    ws_path = Path(workspace).resolve()
    ws_raw = str(ws_path)
    ws_display = _format_prompt_path(ws_raw)
    has_special = bool(_SPECIAL_PATH_CHAR_RE.search(ws_raw) or '"' in ws_raw)
    if has_special:
        cmd_guidance = (
            "所有文件读取、搜索与只读 git 查询必须显式使用上述目标仓库绝对路径，"
            "禁止依赖当前目录相对路径，且禁止修改仓库文件或执行 git 写操作。"
        )
    else:
        cmd_guidance = (
            f'所有文件读取、搜索与只读 git 查询必须显式使用上述绝对路径（例如 git -C "{ws_raw}" status / diff / log），'
            "禁止依赖当前目录相对路径，且禁止修改仓库文件或执行 git 写操作。"
        )
    lines = [
        "[隔离启动目录锚点]",
        f"进程启动目录为空隔离目录（仅用于隔绝目标仓库 .env），目标仓库绝对路径为: {ws_display}",
        cmd_guidance,
    ]
    agents_md = ws_path / "AGENTS.md"
    try:
        resolved_agents = agents_md.resolve()
        if agents_md.is_file() and resolved_agents.is_relative_to(ws_path):
            lines.append(f"目标仓库根目录存在项目规则文件 {_format_prompt_path(resolved_agents)}，审查前请先读取。")
    except OSError:
        pass
    return "\n".join(lines)


def _normalize_isolated_header(header: str, target_workspace: Path) -> str:
    if not header:
        return header
    ws_display = _format_prompt_path(target_workspace)
    out_lines: list[str] = []
    for line in header.replace("\r\n", "\n").split("\n"):
        if line.startswith("工作目录:") or line.startswith("目标仓库路径:"):
            out_lines.append(f"目标仓库路径: {ws_display}")
        else:
            out_lines.append(line)
    return "\n".join(out_lines)


def build_worker_argv(
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    model: str | None = None,
    effort: str | None = None,
    resume_session_id: str = "",
    timeout_seconds: int = 1200,
    read_only: bool = False,
) -> list[str]:
    adapter = get_registry().get(cli.role)
    if adapter is None:
        raise ValueError(f"unsupported_role: {cli.role}")
    return _call_adapter_build_argv(
        adapter,
        cli,
        workspace=workspace,
        prompt=prompt,
        model=model,
        effort=effort,
        resume_session_id=resume_session_id,
        timeout_seconds=timeout_seconds,
        read_only=read_only,
    )


def _is_success_terminal_event(event: dict[str, Any]) -> bool:
    if event.get("is_error") or event.get("error"):
        return False
    projection = event.get("projection") if isinstance(event.get("projection"), dict) else {}
    result = event.get("result") if isinstance(event.get("result"), dict) else {}
    failed_statuses = ("failed", "error", "cancelled")
    if any(
        str(scope.get("status") or "").strip().lower() in failed_statuses
        for scope in (event, projection, result)
    ):
        return False
    reason = event.get("reason") if isinstance(event.get("reason"), dict) else {}
    reason_kind = str(reason.get("kind") or "").strip().lower()
    if reason_kind in failed_statuses:
        return False
    if event.get("type") == "final" and reason_kind and reason_kind != "completed":
        return False
    return True


def _stream_has_confirmed_terminal_success(adapter: Any, raw_stdout: bytes) -> bool:
    confirmed = False
    replay_state = adapter.new_stream_state()
    for event in parse_jsonl_events(raw_stdout):
        is_term, revoke_early, _ = adapter.advance_stream_state(
            replay_state, event, provisional=False,
        )
        if revoke_early:
            confirmed = False
        if is_term and _is_success_terminal_event(event):
            confirmed = True
        elif (
            event.get("type") in ("error", "turn.failed")
            or event.get("is_error")
            or event.get("error")
            or (is_term and not _is_success_terminal_event(event))
        ):
            confirmed = False
    return confirmed


def _is_terminal_worker_event(role: str, event: dict[str, Any]) -> bool:
    adapter = get_registry().get(role)
    if adapter is None:
        return False
    return adapter.is_terminal_event(event)


def parse_worker_output(role: str, raw_stdout: bytes) -> tuple[bool, str, str, str]:
    """Return `(completed_event_seen, session_id, actual_model, summary)`."""
    adapter = get_registry().get(role)
    if adapter is None:
        return False, "", "", ""
    return adapter.parse_output(raw_stdout)


def extract_live_activity(role: str, event: dict[str, Any], workspace: Path | None = None) -> tuple[str, str, int] | None:
    """Extract sanitized `(phase, current_action, tool_call_delta)` from one JSONL event."""
    if not isinstance(event, dict):
        return None
    adapter = get_registry().get(role)
    if adapter is None:
        return None
    return adapter.extract_live_activity(event, workspace)


def _fit_win32_cmdline_full(
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    model: str | None,
    effort: str | None,
    resume_session_id: str,
    timeout_seconds: int = 1200,
    adapter: Any | None = None,
    mandatory_blocks: list[str] | None = None,
    prompt_sections: PromptSections | None = None,
    read_only: bool = False,
) -> tuple[list[str], str, int]:
    """Fit prompt into Win32 30k cmdline budget while NEVER silently truncating mandatory blocks or mid-slicing mentions."""
    argv, tx_prompt, nbytes, _ = _fit_win32_cmdline_structured(
        cli,
        workspace=workspace,
        prompt=prompt,
        model=model,
        effort=effort,
        resume_session_id=resume_session_id,
        timeout_seconds=timeout_seconds,
        adapter=adapter,
        mandatory_blocks=mandatory_blocks,
        prompt_sections=prompt_sections,
        read_only=read_only,
    )
    return argv, tx_prompt, nbytes


def _fit_win32_cmdline_structured(
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    model: str | None,
    effort: str | None,
    resume_session_id: str,
    timeout_seconds: int = 1200,
    adapter: Any | None = None,
    mandatory_blocks: list[str] | None = None,
    prompt_sections: PromptSections | None = None,
    read_only: bool = False,
) -> tuple[list[str], str, int, list[int] | None]:
    """Return `(argv, transmitted_prompt, actual_bytes, transmitted_mention_ids)` enforcing full mandatory blocks & atomic mentions."""
    def _mk(p_text: str) -> list[str]:
        if adapter is not None:
            return _call_adapter_build_argv(
                adapter,
                cli,
                workspace=workspace,
                prompt=p_text,
                model=model,
                effort=effort,
                resume_session_id=resume_session_id,
                timeout_seconds=timeout_seconds,
                read_only=read_only,
            )
        return build_worker_argv(
            cli,
            workspace=workspace,
            prompt=p_text,
            model=model,
            effort=effort,
            resume_session_id=resume_session_id,
            timeout_seconds=timeout_seconds,
            read_only=read_only,
        )

    def _cmdline_fits(p_text: str) -> bool:
        if not _is_win32_cmdline_platform():
            return True
        return _win32_cmdline_utf16_units(_mk(p_text)) <= 30_000

    # Preferred structured path (P1-4): NEVER reverse-parse `\n\n`, NEVER lose hard constraints/decisions/specs, NEVER slice mentions!
    if prompt_sections is not None:
        best_prompt, tx_mids = _fit_sections_to_budget(prompt_sections, _cmdline_fits)
        best_argv = _mk(best_prompt)
        return best_argv, best_prompt, len(best_prompt.encode("utf-8")), tx_mids

    argv = _mk(prompt)
    if not _is_win32_cmdline_platform() or _win32_cmdline_utf16_units(argv) <= 30_000:
        return argv, prompt, len(prompt.encode("utf-8")), None

    # Fallback unstructured path (legacy direct callers): still preserve mandatory blocks without dropping hard constraints!
    detected_mandatory: list[str] = []
    seen_mandatory: set[str] = set()
    for blk in (mandatory_blocks or ()):
        if blk and blk not in seen_mandatory:
            seen_mandatory.add(blk)
            detected_mandatory.append(blk)
    for sec in prompt.split("\n\n"):
        if (
            sec.startswith("[隔离启动目录锚点]")
            or sec.startswith("[已拍板决定")
            or sec.startswith("已拍板决定（必须严格遵守）:")
            or sec.startswith("[产物验收规格]")
            or sec.startswith("批准修改路径")
            or sec.startswith("硬性约束:")
            or sec.startswith("验收门禁命令")
        ):
            if sec not in seen_mandatory:
                seen_mandatory.add(sec)
                detected_mandatory.append(sec)
    mandatory_suffix = ("\n\n" + "\n\n".join(detected_mandatory)) if detected_mandatory else ""
    if mandatory_suffix:
        if _win32_cmdline_utf16_units(_mk(mandatory_suffix.lstrip("\n"))) > 30_000:
            raise PromptBudgetExceededError("必传硬性约束、已拍板决定或产物规格超出 Windows 命令行上限，已拒绝静默截断")
        base_prompt = prompt
        for m_sec in detected_mandatory:
            base_prompt = base_prompt.replace("\n\n" + m_sec, "").replace(m_sec, "")
    else:
        base_prompt = prompt

    lo, hi = 0, len(base_prompt)
    best: list[str] | None = None
    best_prompt = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand_prompt = (base_prompt[:mid].rstrip() + mandatory_suffix).lstrip("\n")
        cand = _mk(cand_prompt)
        if _win32_cmdline_utf16_units(cand) <= 30_000:
            best = cand
            best_prompt = cand_prompt
            lo = mid + 1
        else:
            hi = mid - 1
    if best is None:
        raise PromptBudgetExceededError("提示词超出 Windows 命令行上限")
    return best, best_prompt, len(best_prompt.encode("utf-8")), None


def _fit_win32_cmdline_with_bytes(
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    model: str | None,
    effort: str | None,
    resume_session_id: str,
    timeout_seconds: int = 1200,
    adapter: Any | None = None,
    read_only: bool = False,
) -> tuple[list[str], int]:
    argv, _, nbytes = _fit_win32_cmdline_full(
        cli,
        workspace=workspace,
        prompt=prompt,
        model=model,
        effort=effort,
        resume_session_id=resume_session_id,
        timeout_seconds=timeout_seconds,
        adapter=adapter,
        read_only=read_only,
    )
    return argv, nbytes


def _fit_win32_cmdline(
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    model: str | None,
    effort: str | None,
    resume_session_id: str,
    timeout_seconds: int = 1200,
    adapter: Any | None = None,
    read_only: bool = False,
) -> list[str]:
    argv, _ = _fit_win32_cmdline_with_bytes(
        cli,
        workspace=workspace,
        prompt=prompt,
        model=model,
        effort=effort,
        resume_session_id=resume_session_id,
        timeout_seconds=timeout_seconds,
        adapter=adapter,
        read_only=read_only,
    )
    return argv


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


_QUOTA_ERROR = re.compile(
    r"\b(?:http(?:\s+status)?|status(?:[ _-]?code)?|error(?:[ _-]?code)?|code)\s*[:=#(]?\s*429\b|"
    r"(?<![A-Za-z0-9_./\\-])(?:provider\.go-limit|gousagelimiterror|usage\s+limit\s+reached|"
    r"rate[ _-]?limit(?:_exceeded|\s+(?:exceeded|reached))|"
    r"insufficient_quota|quota\s+exceeded|too\s+many\s+requests)(?![A-Za-z0-9_/\\-]|\.[A-Za-z0-9_])",
    re.I,
)
_AUTH_ERROR = re.compile(
    r"\b(?:http(?:\s+status)?|status(?:[ _-]?code)?|error(?:[ _-]?code)?|code)\s*[:=#(]?\s*(?:401|403)\b|"
    r"\b403\s+forbidden\b|\b401\s+unauthorized\b|"
    r"(?<![A-Za-z0-9_./\\-])(?:invalid_api_key|authentication_error|unauthorized|token\s+expired|"
    r"(?:invalid|missing|incorrect|expired|bad)\s+api[ _-]?key|"
    r"api[ _-]?key\s+(?:is\s+)?(?:invalid|missing|incorrect|expired|required|not\s+set))(?![A-Za-z0-9_/\\-]|\.[A-Za-z0-9_])",
    re.I,
)
_PLAIN_OTHER_HTTP_ERROR = re.compile(
    r"\b(?:http(?:\s+status)?|status(?:[ _-]?code)?)\s*[:=#(]?\s*"
    r"(?!(?:401|403|429)\b)[45]\d{2}\b|"
    r"\b(?!(?:401|403|429)\b)[45]\d{2}\s+(?:"
    r"internal\s+server\s+error|bad\s+gateway|service\s+unavailable|gateway\s+timeout|"
    r"bad\s+request|not\s+found|request\s+timeout|conflict|payload\s+too\s+large|"
    r"unprocessable\s+(?:entity|content)"
    r")\b",
    re.I,
)
_RESET_HINT = re.compile(
    r"(?:\d{1,4}[- ]hours?,?\s*)?resets in\s+(?:\d{1,8}\s*(?:hours?|minutes?|seconds?|[hmsd])\s*){1,4}", re.I,
)
_TOOL_EVENT_TYPES = frozenset((
    "tool_use", "tool_result", "tool_call", "tool.updated", "tool.start",
    "item.started", "item.completed", "part.started", "part.delta", "part.upserted",
))
_EXPLICIT_TOOL_PHASES = frozenset(("editing", "reading", "running_cmd", "testing"))
_QUOTA_EARLY_STOP_MIN_RETRY_MS = 60000
_DIAGNOSTIC_TAIL_LIMIT = 3072
_REDACT_INPUT_LIMIT = 16384
_STREAM_TAIL_WINDOW_CHARS = 16384
_MULTILINE_JSON_MAX_CHARS = 65536
_MULTILINE_JSON_MAX_LINES = 512
_UNPARSEABLE_JSON_MARKER = "[unparseable JSON diagnostic omitted]"
_TRUNCATION_MARKER = "...[truncated]..."
_SENSITIVE_JSON_KEY_SUFFIX_RE = re.compile(r"(?:^|[_-])key$", re.I)
_JSON_STRING_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"')
_JSON_OUT_SPECIAL_RE = re.compile(r'["{}\[\]]')
_JSON_IN_SPECIAL_RE = re.compile(r'["\\]')
_HTTP_STATUS_TEXT_RE = re.compile(
    r"\b(?:http(?:\s+status)?|status(?:[ _-]?code)?)\s*[:=#(]?\s*(?:401|403|429)\b|"
    r"\b403\s+forbidden\b|\b401\s+unauthorized\b|\b429\s+too\s+many\s+requests\b",
    re.I,
)



def _head_tail_truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(_TRUNCATION_MARKER):
        return text[:limit]
    tail_len = (limit - len(_TRUNCATION_MARKER)) // 2
    head_len = limit - len(_TRUNCATION_MARKER) - tail_len
    tail = text[-tail_len:] if tail_len else ""
    return text[:head_len] + _TRUNCATION_MARKER + tail


def _redact_text_with_pem_state(text: str, pem_state: dict[str, bool]) -> tuple[str, bool]:
    """Redact text line-by-line carrying cross-frame multi-line PEM state.

    Returns `(redacted_text, unmatched_end)` where `unmatched_end` reports an orphan END marker
    encountered outside an active PEM block.
    """
    unmatched_end = False
    out_lines: list[str] = []
    for line in text.split("\n"):
        if pem_state.get("in_pem"):
            out_lines.append("[SECRET_REDACTED]")
            if _PEM_END_RE.search(line):
                pem_state["in_pem"] = False
            continue
        begin_match = _PEM_BEGIN_RE.search(line)
        if begin_match is not None:
            out_lines.append("[SECRET_REDACTED]")
            if _PEM_END_RE.search(line, begin_match.end()) is None:
                pem_state["in_pem"] = True
            continue
        if _PEM_END_RE.search(line):
            unmatched_end = True
            out_lines.append("[SECRET_REDACTED]")
            continue
        out_lines.append(redact_secrets_only(_head_tail_truncate(line, _REDACT_INPUT_LIMIT)))
    return "\n".join(out_lines), unmatched_end


def _redact_json_value(
    value: Any, key: str = "", *, _depth: int = 0, pem_state: dict[str, bool] | None = None,
) -> Any:
    if pem_state is None:
        pem_state = {"in_pem": False}
    normalized_key = key.casefold()
    numeric_metric = normalized_key in _NUMERIC_TOKEN_METRIC_KEYS and (
        (isinstance(value, int) and not isinstance(value, bool))
        or (
            isinstance(value, str)
            and value.isascii()
            and bool(re.fullmatch(r"[0-9]+", value))
        )
    )
    if key and not numeric_metric and (
        _SENSITIVE_KEY_RE.search(key) or _SENSITIVE_JSON_KEY_SUFFIX_RE.search(key)
    ):
        return "[SECRET_REDACTED]"
    if isinstance(value, dict):
        return {
            k: _redact_json_value(v, str(k), _depth=_depth + 1, pem_state=pem_state)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            _redact_json_value(item, _depth=_depth + 1, pem_state=pem_state)
            for item in value
        ]
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if _depth < 6 and len(stripped) <= _REDACT_INPUT_LIMIT and (
        (stripped.startswith("{") and stripped.endswith("}"))
        or (stripped.startswith("[") and stripped.endswith("]"))
    ):
        try:
            nested = json.loads(stripped)
        except ValueError:
            nested = None
        if isinstance(nested, (dict, list)):
            return json.dumps(
                _redact_json_value(nested, _depth=_depth + 1, pem_state=pem_state),
                ensure_ascii=False,
            )
    redacted, unmatched_end = _redact_text_with_pem_state(value, pem_state)
    if unmatched_end:
        pem_state["unmatched_end"] = True
    return redacted


def _cap_json_strings(value: Any, limit: int) -> Any:
    if isinstance(value, dict):
        return {k: _cap_json_strings(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_cap_json_strings(item, limit) for item in value]
    if isinstance(value, str) and len(value) > max(64, limit):
        return _head_tail_truncate(value, max(64, limit))
    return value


def _fit_json_diagnostic_line(value: Any) -> str:
    serialized = json.dumps(value, ensure_ascii=False)
    if len(serialized) <= _DIAGNOSTIC_TAIL_LIMIT:
        return serialized
    low, high = 0, _REDACT_INPUT_LIMIT
    best = ""
    while low <= high:
        middle = (low + high) // 2
        candidate = json.dumps(_cap_json_strings(value, middle), ensure_ascii=False)
        if len(candidate) <= _DIAGNOSTIC_TAIL_LIMIT:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    if best:
        return best
    if isinstance(value, dict):
        event_type = str(value.get("type") or "diagnostic")[:64]
        return json.dumps({"type": event_type, "truncated": True}, ensure_ascii=False)
    return json.dumps([], ensure_ascii=False)


def _scan_json_struct(
    line: str, depth: int = 0, in_string: bool = False, escape: bool = False,
) -> tuple[int, bool, bool]:
    """Track `{}`/`[]` depth across a physical line with JSON string/escape awareness."""
    if not in_string and not escape:
        stripped = _JSON_STRING_TOKEN_RE.sub("", line)
        if '"' not in stripped and "\\" not in stripped:
            return (
                depth
                + stripped.count("{") + stripped.count("[")
                - stripped.count("}") - stripped.count("]"),
                False,
                False,
            )
    idx = 0
    length = len(line)
    if escape:
        idx = 1
        escape = False
    while idx < length:
        if in_string:
            match = _JSON_IN_SPECIAL_RE.search(line, idx)
            if match is None:
                return depth, True, False
            if match.group() == "\\":
                if match.end() >= length:
                    return depth, True, True
                idx = match.end() + 1
            else:
                in_string = False
                idx = match.end()
            continue
        match = _JSON_OUT_SPECIAL_RE.search(line, idx)
        if match is None:
            return depth, False, False
        char = match.group()
        if char == '"':
            in_string = True
        elif char == "{" or char == "[":
            depth += 1
        else:
            depth -= 1
        idx = match.end()
    return depth, in_string, False


def _advance_pem_state_light(line: str, in_pem: bool) -> bool:
    if in_pem:
        return _PEM_END_RE.search(line) is None
    begin_match = _PEM_BEGIN_RE.search(line)
    if begin_match is not None:
        return _PEM_END_RE.search(line, begin_match.end()) is None
    return False


def _advance_pem_state_from_obj(value: Any, in_pem: bool, *, _depth: int = 0) -> bool:
    """Advance cross-frame PEM state from decoded JSON leaves (including nested JSON strings)."""
    if isinstance(value, dict):
        for item in value.values():
            in_pem = _advance_pem_state_from_obj(item, in_pem, _depth=_depth + 1)
        return in_pem
    if isinstance(value, list):
        for item in value:
            in_pem = _advance_pem_state_from_obj(item, in_pem, _depth=_depth + 1)
        return in_pem
    if not isinstance(value, str):
        return in_pem
    text = value
    # Fast path: markers always contain the literal word PRIVATE (even when spaces are \u0020-escaped
    # outside nested JSON); no marker means in_pem stays unchanged and no regex needs to run.
    if "PRIVATE" not in text and "\\u" not in text:
        return in_pem
    stripped = text.strip()
    if _depth < 6 and len(stripped) <= _REDACT_INPUT_LIMIT and (
        (stripped.startswith("{") and stripped.endswith("}"))
        or (stripped.startswith("[") and stripped.endswith("]"))
    ):
        try:
            nested = json.loads(stripped)
        except ValueError:
            nested = None
        if isinstance(nested, (dict, list)):
            return _advance_pem_state_from_obj(nested, in_pem, _depth=_depth + 1)
    if "PRIVATE KEY" not in text:
        return in_pem
    for line in text.split("\n"):
        in_pem = _advance_pem_state_light(line, in_pem)
    return in_pem


def _advance_pem_state_from_raw_json_line(line: str, in_pem: bool) -> bool:
    """Advance PEM state from raw JSON line text without buffering the whole block."""
    if "PRIVATE" not in line and "\\u" not in line:
        return in_pem
    matched = False
    for match in _JSON_STRING_TOKEN_RE.finditer(line):
        matched = True
        try:
            decoded = json.loads(match.group(0))
        except ValueError:
            continue
        if isinstance(decoded, str):
            in_pem = _advance_pem_state_from_obj(decoded, in_pem)
    if not matched:
        return _advance_pem_state_light(line, in_pem)
    return in_pem


def _signal_from_provider_info(info: dict[str, Any]) -> dict[str, Any] | None:
    if _provider_error_strength(info) < 2:
        return None
    signal: dict[str, Any] = {"type": "error"}
    status_code = info.get("status_code")
    if status_code is not None:
        signal["status"] = status_code
    retry_after_ms = info.get("retry_after_ms")
    if retry_after_ms is not None:
        signal["retryAfterMs"] = retry_after_ms
    semantic_text = str(info.get("semantic_text") or "")
    quota_hit = status_code == 429 or bool(_QUOTA_ERROR.search(semantic_text))
    auth_hit = status_code in (401, 403) or bool(_AUTH_ERROR.search(semantic_text))
    if quota_hit:
        signal["code"] = "rate_limit_exceeded"
    elif auth_hit:
        signal["code"] = "invalid_api_key"
    return signal


class _OversizedJsonTracker:
    """Stream JSON tokens line-by-line to extract authoritative fields in O(1) memory."""

    _AUTHORITATIVE_PATHS = frozenset((
        (),
        ("error",),
        ("result",),
        ("projection",),
        ("reason",),
        ("response",),
        ("error", "data"),
        ("error", "response"),
        ("result", "error"),
    ))
    _STATUS_KEYS = ("status", "statusCode", "status_code", "httpStatus", "http_status", "code")
    _RETRY_KEYS = ("retryAfterMs", "retry_after_ms")
    _SEMANTIC_KEYS = frozenset(("type", "name", "code", "message"))
    _TRACKED_KEYS = frozenset(_STATUS_KEYS + _RETRY_KEYS + ("type", "name", "message", "is_error"))
    _STATUS_PRIORITY = (
        ("error",),
        ("error", "data"),
        ("error", "response"),
        ("response",),
        ("result", "error"),
        ("result",),
        (),
    )
    _KEY_LIMIT = 64
    _VALUE_LIMIT = 128
    _SEMANTIC_CHUNK = 1024
    _SEMANTIC_OVERLAP = 256

    def __init__(self) -> None:
        self._stack: list[dict[str, Any]] = []
        self._ignored_depth = 0
        self._fields: dict[tuple[str, ...], dict[str, Any]] = {}
        self.top_type: str | None = None
        self.quota_semantic = False
        self.auth_semantic = False
        self._in_string = False
        self._escape_pending = False
        self._unicode_hex: str | None = None
        self._str_role = ""
        self._str_path: tuple[str, ...] | None = None
        self._str_key: str | None = None
        self._str_exact = False
        self._str_limit = 0
        self._str_chars: list[str] = []
        self._str_overflow = False
        self._str_semantic = False
        self._str_sem_buf: list[str] = []
        self._scalar_chars: list[str] = []
        self._scalar_overflow = False

    def feed_line(self, line: str) -> None:
        for ch in line:
            if self._in_string:
                self._consume_string_char(ch)
                continue
            if ch.isspace():
                self._flush_scalar()
                continue
            if ch == '"':
                self._flush_scalar()
                self._start_string()
                continue
            if ch in "{}[]:,":
                self._flush_scalar()
                self._handle_struct(ch)
                continue
            if len(self._scalar_chars) < 64:
                self._scalar_chars.append(ch)
            else:
                self._scalar_overflow = True
        self._flush_scalar()

    def _reset_string_capture(self) -> None:
        self._str_role = ""
        self._str_path = None
        self._str_key = None
        self._str_exact = False
        self._str_limit = 0
        self._str_chars = []
        self._str_overflow = False
        self._str_semantic = False
        self._str_sem_buf = []

    def _start_string(self) -> None:
        self._in_string = True
        self._escape_pending = False
        self._unicode_hex = None
        self._reset_string_capture()
        if self._ignored_depth or not self._stack:
            return
        frame = self._stack[-1]
        if frame["kind"] == "{":
            if frame["state"] == "key":
                self._str_role = "key"
                self._str_exact = True
                self._str_limit = self._KEY_LIMIT
            elif frame["state"] == "value":
                self._str_role = "value"
                path = frame["path"]
                key = frame["key"]
                self._str_path = path
                self._str_key = key
                if path is not None and path in self._AUTHORITATIVE_PATHS and key in self._TRACKED_KEYS:
                    if key in self._SEMANTIC_KEYS:
                        self._str_semantic = True
                    if key != "message":
                        self._str_exact = True
                        self._str_limit = self._VALUE_LIMIT
        elif frame["kind"] == "[" and frame["state"] == "value":
            self._str_role = "array"

    def _consume_string_char(self, ch: str) -> None:
        if self._unicode_hex is not None:
            if ch in "0123456789abcdefABCDEF":
                self._unicode_hex += ch
                if len(self._unicode_hex) == 4:
                    self._append_decoded_char(chr(int(self._unicode_hex, 16)))
                    self._unicode_hex = None
                return
            self._unicode_hex = None
        if self._escape_pending:
            self._escape_pending = False
            if ch == "u":
                self._unicode_hex = ""
                return
            mapping = {
                '"': '"', "\\": "\\", "/": "/",
                "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
            }
            self._append_decoded_char(mapping.get(ch, ch))
            return
        if ch == "\\":
            self._escape_pending = True
            return
        if ch == '"':
            self._finish_string()
            self._in_string = False
            return
        self._append_decoded_char(ch)

    def _append_decoded_char(self, ch: str) -> None:
        if self._str_exact and not self._str_overflow:
            if len(self._str_chars) < self._str_limit:
                self._str_chars.append(ch)
            else:
                self._str_overflow = True
                self._str_chars = []
        if self._str_semantic:
            self._str_sem_buf.append(ch)
            if len(self._str_sem_buf) >= self._SEMANTIC_CHUNK:
                self._note_semantic("".join(self._str_sem_buf))
                self._str_sem_buf = self._str_sem_buf[-self._SEMANTIC_OVERLAP:]

    def _note_semantic(self, text: str) -> None:
        if not text:
            return
        if not self.quota_semantic and _QUOTA_ERROR.search(text):
            self.quota_semantic = True
        if not self.auth_semantic and _AUTH_ERROR.search(text):
            self.auth_semantic = True

    def _finish_string(self) -> None:
        role = self._str_role
        value = "".join(self._str_chars) if self._str_exact and not self._str_overflow else None
        if self._str_semantic and self._str_sem_buf:
            self._note_semantic("".join(self._str_sem_buf))
        if role == "key":
            if self._stack:
                frame = self._stack[-1]
                if frame["kind"] == "{" and frame["state"] == "key":
                    frame["key"] = value
                    frame["state"] = "colon"
        elif role == "value":
            if self._stack:
                frame = self._stack[-1]
                if frame["kind"] == "{" and frame["state"] == "value":
                    path = self._str_path
                    key = self._str_key
                    if path is not None and key is not None:
                        self._record_string(path, key, value, self._str_overflow)
                    frame["state"] = "comma"
                    frame["key"] = None
        elif role == "array":
            if self._stack:
                frame = self._stack[-1]
                if frame["kind"] == "[" and frame["state"] == "value":
                    frame["state"] = "comma"
        self._reset_string_capture()

    def _record_string(
        self, path: tuple[str, ...], key: str, value: str | None, overflow: bool,
    ) -> None:
        if path not in self._AUTHORITATIVE_PATHS or key not in self._TRACKED_KEYS:
            return
        fields = self._fields.setdefault(path, {})
        if key in self._STATUS_KEYS:
            fields[key] = None if overflow else _coerce_http_status(value)
        elif key in self._RETRY_KEYS:
            fields[key] = None if overflow else _coerce_retry_ms(value)
        elif key == "is_error":
            fields[key] = True if overflow else bool(value)
        elif key == "type":
            fields[key] = value
            if path == ():
                self.top_type = value

    def _flush_scalar(self) -> None:
        if not self._scalar_chars and not self._scalar_overflow:
            return
        overflow = self._scalar_overflow
        token = "" if overflow else "".join(self._scalar_chars)
        self._scalar_chars = []
        self._scalar_overflow = False
        if overflow or self._ignored_depth:
            return
        if not self._stack:
            return
        frame = self._stack[-1]
        if frame["kind"] == "{":
            if frame["state"] != "value":
                return
            path = frame["path"]
            key = frame["key"]
            frame["state"] = "comma"
            frame["key"] = None
            if path is not None and key is not None:
                self._record_scalar(path, key, token)
        elif frame["kind"] == "[" and frame["state"] == "value":
            frame["state"] = "comma"

    def _record_scalar(self, path: tuple[str, ...], key: str, token: str) -> None:
        if path not in self._AUTHORITATIVE_PATHS or key not in self._TRACKED_KEYS:
            return
        fields = self._fields.setdefault(path, {})
        if key in self._STATUS_KEYS:
            number: int | None = None
            if token.isdigit() or (token.startswith("-") and token[1:].isdigit()):
                try:
                    number = int(token)
                except ValueError:
                    number = None
            fields[key] = _coerce_http_status(number) if number is not None else None
        elif key in self._RETRY_KEYS:
            number = int(token) if token.isdigit() else None
            fields[key] = _coerce_retry_ms(number) if number is not None else None
        elif key == "is_error":
            if token == "true":
                fields[key] = True
            elif token in ("false", "null"):
                fields[key] = False
            else:
                try:
                    fields[key] = bool(float(token))
                except ValueError:
                    fields[key] = True
        elif key == "type":
            fields[key] = token
            if path == ():
                self.top_type = token

    def _handle_struct(self, ch: str) -> None:
        if ch in "{[":
            if self._ignored_depth:
                self._ignored_depth += 1
                return
            if not self._stack:
                child_path: tuple[str, ...] | None = ()
            else:
                frame = self._stack[-1]
                if frame["kind"] == "{":
                    if frame["state"] == "value":
                        parent_path = frame["path"]
                        key = frame["key"]
                        if parent_path is not None and key is not None and len(parent_path) < 3:
                            child_path = parent_path + (key,)
                        else:
                            child_path = None
                        frame["state"] = "comma"
                        frame["key"] = None
                    else:
                        child_path = None
                else:
                    if frame["state"] == "value":
                        child_path = frame["path"]
                        frame["state"] = "comma"
                    else:
                        child_path = None
            if len(self._stack) >= 4:
                self._ignored_depth += 1
                return
            self._stack.append({
                "kind": ch,
                "path": child_path,
                "state": "key" if ch == "{" else "value",
                "key": None,
            })
            return
        if ch in "}]":
            if self._ignored_depth:
                self._ignored_depth -= 1
            elif self._stack:
                self._stack.pop()
            return
        if self._ignored_depth:
            return
        if ch == ":":
            if self._stack:
                frame = self._stack[-1]
                if frame["kind"] == "{" and frame["state"] == "colon":
                    frame["state"] = "value"
            return
        if ch == ",":
            if self._stack:
                frame = self._stack[-1]
                if frame["kind"] == "{":
                    if frame["state"] == "comma":
                        frame["state"] = "key"
                        frame["key"] = None
                elif frame["state"] == "comma":
                    frame["state"] = "value"

    def status_code(self) -> int | None:
        for path in self._STATUS_PRIORITY:
            fields = self._fields.get(path)
            if not fields:
                continue
            for key in self._STATUS_KEYS:
                code = fields.get(key)
                if code is not None:
                    return code
        return None

    def retry_after_ms(self) -> int | None:
        for path in self._STATUS_PRIORITY:
            fields = self._fields.get(path)
            if not fields:
                continue
            for key in self._RETRY_KEYS:
                retry_ms = fields.get(key)
                if retry_ms is not None:
                    return retry_ms
        return None

    def is_tool_event(self) -> bool:
        return str(self.top_type or "").strip().lower() in _TOOL_EVENT_TYPES

    def signal(self) -> dict[str, Any] | None:
        status_code = self.status_code()
        if status_code is None and not self.quota_semantic and not self.auth_semantic:
            return None
        signal: dict[str, Any] = {"type": "error"}
        if status_code is not None:
            signal["status"] = status_code
        retry_ms = self.retry_after_ms()
        if retry_ms is not None:
            signal["retryAfterMs"] = retry_ms
        quota_hit = status_code == 429 or self.quota_semantic
        auth_hit = status_code in (401, 403) or self.auth_semantic
        if quota_hit:
            signal["code"] = "rate_limit_exceeded"
        elif auth_hit:
            signal["code"] = "invalid_api_key"
        return signal


def _iter_stream_frames(text: str, *, complete: bool = True):
    """Yield `(kind, value, pem_before)` logical frames from complete or historical streams."""
    lines = text.split("\n") if complete else _diagnostic_lines_from_tail(text)
    pem_light = False
    idx = 0
    while idx < len(lines):
        line = lines[idx].strip()
        idx += 1
        if not line or line.startswith(("at ", "Traceback (", 'File "')):
            continue
        pem_before = pem_light

        if line.startswith("{") or (line.startswith("[") and not pem_before):
            try:
                candidate = json.loads(line)
            except ValueError:
                candidate = None
            if isinstance(candidate, dict) or (isinstance(candidate, list) and not pem_before):
                pem_light = _advance_pem_state_from_obj(candidate, pem_before)
                yield "json", candidate, pem_before
                continue

        pem_light = _advance_pem_state_light(line, pem_light)

        if not pem_before and line.startswith(("{", "[")):
            depth, in_string, escape = _scan_json_struct(line)
            if line.startswith("[") and depth <= 0:
                yield "plain", line, pem_before
                continue

            collected = [line]
            collected_chars = len(line)
            collected_line_count = 1
            oversized = (
                collected_chars > _MULTILINE_JSON_MAX_CHARS
                or collected_line_count > _MULTILINE_JSON_MAX_LINES
            )
            tracker: _OversizedJsonTracker | None = None
            if oversized:
                tracker = _OversizedJsonTracker()
                pem_light = pem_before
                for collected_line in collected:
                    pem_light = _advance_pem_state_from_raw_json_line(collected_line, pem_light)
                    tracker.feed_line(collected_line)
                collected = []
            while depth > 0 and idx < len(lines):
                next_line = lines[idx].strip()
                idx += 1
                if not next_line:
                    continue
                if oversized:
                    pem_light = _advance_pem_state_from_raw_json_line(next_line, pem_light)
                    if tracker is not None:
                        tracker.feed_line(next_line)
                else:
                    pem_light = _advance_pem_state_light(next_line, pem_light)
                    collected.append(next_line)
                    collected_chars += len(next_line) + 1
                    collected_line_count += 1
                    if (
                        collected_chars > _MULTILINE_JSON_MAX_CHARS
                        or collected_line_count > _MULTILINE_JSON_MAX_LINES
                    ):
                        oversized = True
                        tracker = _OversizedJsonTracker()
                        pem_light = pem_before
                        for collected_line in collected:
                            pem_light = _advance_pem_state_from_raw_json_line(collected_line, pem_light)
                            tracker.feed_line(collected_line)
                        collected = []
                depth, in_string, escape = _scan_json_struct(
                    next_line, depth, in_string, escape,
                )

            if oversized:
                if tracker is None:
                    tracker = _OversizedJsonTracker()
                if tracker.is_tool_event():
                    yield "unparseable", None, pem_before
                    continue
                oversized_signal = tracker.signal()
                if oversized_signal is not None:
                    yield "unparseable", None, pem_before
                    yield "signal", oversized_signal, pem_before
                    continue
                if line.startswith("{"):
                    yield "oversized_error", None, pem_before
                else:
                    yield "unparseable", None, pem_before
                continue

            try:
                block_obj = json.loads("\n".join(collected))
            except ValueError:
                block_obj = None
            if isinstance(block_obj, (dict, list)):
                pem_light = _advance_pem_state_from_obj(block_obj, pem_before)
                yield "json", block_obj, pem_before
                continue

            # Corrupted/EOF-truncated block: never recover ambiguous child fields for display/outlets.
            yield "unparseable", None, pem_before
            recovery_pem = pem_before
            for part_idx, part in enumerate(collected):
                candidate_line = part.strip()
                candidate_obj: dict[str, Any] | list[Any] | None = None
                if candidate_line.startswith(("{", "[")):
                    try:
                        parsed_part = json.loads(candidate_line)
                    except ValueError:
                        parsed_part = None
                    if isinstance(parsed_part, (dict, list)):
                        candidate_obj = parsed_part
                if candidate_obj is None:
                    recovery_pem = _advance_pem_state_light(part, recovery_pem)
                    continue
                recovery_pem = _advance_pem_state_from_obj(candidate_obj, recovery_pem)
                if part_idx == 0 or not isinstance(candidate_obj, dict):
                    continue
                signal = _signal_from_provider_info(
                    _extract_provider_error_info([(candidate_obj, False)]),
                )
                if signal is not None:
                    yield "signal", signal, pem_before
            pem_light = recovery_pem
            continue

        yield "plain", line, pem_before


def _redacted_stream_tail(raw_bytes: bytes) -> str:
    if not raw_bytes:
        return ""
    text = raw_bytes.decode("utf-8", errors="replace")
    units: deque[tuple[str, Any, bool, int]] = deque()
    window_chars = 0
    for kind, value, pem_before in _iter_stream_frames(text, complete=True):
        if kind == "signal":
            continue
        if kind == "json":
            cost = len(json.dumps(value, ensure_ascii=False)) + 1
        elif kind == "plain":
            cost = len(value) + 1
        else:
            cost = 1
        units.append((kind, value, pem_before, cost))
        window_chars += cost
        while len(units) > 1 and window_chars - units[0][3] >= _STREAM_TAIL_WINDOW_CHARS:
            window_chars -= units.popleft()[3]

    if not units:
        return ""
    pem_state: dict[str, bool] = {"in_pem": units[0][2]}
    entries: list[list[Any]] = []

    def _mask_previous_non_json() -> None:
        for entry in reversed(entries):
            if entry[1]:
                break
            entry[0] = "[SECRET_REDACTED]"

    def _mask_previous_text_frames() -> None:
        for entry in reversed(entries):
            if not entry[1]:
                entry[0] = "[SECRET_REDACTED]"
                continue
            if isinstance(entry[0], dict) and str(entry[0].get("type") or "").strip().lower() == "text":
                entry[0] = _redact_json_value(entry[0], key="secret")
                continue
            break

    for kind, value, pem_before, _cost in units:
        pem_state["in_pem"] = pem_before
        if kind == "json":
            pem_state["unmatched_end"] = False
            redacted_obj = _redact_json_value(value, pem_state=pem_state)
            if pem_state.pop("unmatched_end", False):
                _mask_previous_text_frames()
            entries.append([redacted_obj, True])
            continue
        if kind in ("unparseable", "oversized_error"):
            entries.append([_UNPARSEABLE_JSON_MARKER, False])
            continue
        redacted_line, unmatched_end = _redact_text_with_pem_state(value, pem_state)
        if unmatched_end:
            _mask_previous_non_json()
        if redacted_line == "[SECRET_REDACTED]":
            entries.append([redacted_line, False])
        else:
            entries.append([redacted_line[-_DIAGNOSTIC_TAIL_LIMIT:], False])

    selected: list[list[Any]] = []
    tail_len = 0
    for entry in reversed(entries):
        rendered = json.dumps(entry[0], ensure_ascii=False) if entry[1] else entry[0]
        added = len(rendered) + (1 if selected else 0)
        if tail_len + added > _DIAGNOSTIC_TAIL_LIMIT:
            if not selected and entry[1]:
                selected.append(entry)
            break
        selected.append(entry)
        tail_len += added
    return "\n".join(
        _fit_json_diagnostic_line(entry[0]) if entry[1] else entry[0]
        for entry in reversed(selected)
    )


def _coerce_http_status(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int) and val in (401, 403, 429):
        return val
    if isinstance(val, str):
        s = val.strip()
        if len(s) == 3 and s.isascii() and s.isdigit():
            num = int(s)
            if num in (401, 403, 429):
                return num
    return None


def _coerce_retry_ms(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int) and 0 < val <= 10**15:
        return val
    if isinstance(val, str):
        s = val.strip()
        if 1 <= len(s) <= 15 and s.isascii() and s.isdigit():
            num = int(s)
            if 0 < num <= 10**15:
                return num
    return None


def _provider_error_message(ev: dict[str, Any]) -> str:
    err_val = ev.get("error")
    err_dict = err_val if isinstance(err_val, dict) else {}
    data_dict = err_dict.get("data") if isinstance(err_dict.get("data"), dict) else {}
    res_obj = ev.get("result") if isinstance(ev.get("result"), dict) else {}
    res_err = res_obj.get("error")
    res_err_dict = res_err if isinstance(res_err, dict) else {}
    reason_obj = ev.get("reason") if isinstance(ev.get("reason"), dict) else {}
    resp_obj = err_dict.get("response") if isinstance(err_dict.get("response"), dict) else {}
    top_resp_obj = ev.get("response") if isinstance(ev.get("response"), dict) else {}
    body_err: dict[str, Any] = {}
    raw_body = resp_obj.get("body") if resp_obj.get("body") is not None else top_resp_obj.get("body")
    if isinstance(raw_body, str) and raw_body.lstrip().startswith("{"):
        try:
            parsed_body = json.loads(raw_body)
            if isinstance(parsed_body, dict):
                inner = parsed_body.get("error")
                body_err = inner if isinstance(inner, dict) else parsed_body
        except ValueError:
            body_err = {}
    elif isinstance(raw_body, dict):
        inner = raw_body.get("error")
        body_err = inner if isinstance(inner, dict) else raw_body
    candidates = (
        err_dict.get("message"),
        data_dict.get("message"),
        body_err.get("message"),
        err_val if isinstance(err_val, str) else None,
        reason_obj.get("message"),
        res_err_dict.get("message"),
        res_err if isinstance(res_err, str) else None,
        ev.get("message"),
        ev.get("result") if isinstance(ev.get("result"), str) else None,
        ev.get("response") if isinstance(ev.get("response"), str) else None,
        ev.get("text") if isinstance(ev.get("text"), str) else None,
    )
    return next((str(c).strip() for c in candidates if isinstance(c, str) and c.strip()), "")


def _extract_provider_error_info(events: list[Any]) -> dict[str, Any]:
    """Extract strongest authoritative structured error info from top-level provider/turn error events.

    Explicitly skips tool-call/tool-result events and NEVER inspects response headers (`headers`),
    so `x-ratelimit-remaining` headers or tool output quoting HTTP 401/403/429 never misclassify.
    """
    best: dict[str, Any] | None = None
    best_strength = 0
    quota_fallback: dict[str, Any] | None = None
    for item in reversed(events):
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], dict):
            ev, pem_before = item
        else:
            ev, pem_before = item, False
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "").strip().lower()
        if ev_type in _TOOL_EVENT_TYPES:
            continue
        err_val = ev.get("error")
        err_dict = err_val if isinstance(err_val, dict) else {}
        data_dict = err_dict.get("data") if isinstance(err_dict.get("data"), dict) else {}
        proj = ev.get("projection") if isinstance(ev.get("projection"), dict) else {}
        res_obj = ev.get("result") if isinstance(ev.get("result"), dict) else {}
        res_err = res_obj.get("error")
        res_err_dict = res_err if isinstance(res_err, dict) else {}
        reason_obj = ev.get("reason") if isinstance(ev.get("reason"), dict) else {}

        # Optional parsed JSON body inside provider error response (e.g. OpenCode `error.response.body`),
        # strictly ignoring `headers`!
        resp_obj = err_dict.get("response") if isinstance(err_dict.get("response"), dict) else {}
        top_resp_obj = ev.get("response") if isinstance(ev.get("response"), dict) else {}
        body_err: dict[str, Any] = {}
        raw_body = resp_obj.get("body") if resp_obj.get("body") is not None else top_resp_obj.get("body")
        if isinstance(raw_body, str) and raw_body.lstrip().startswith("{"):
            try:
                parsed_body = json.loads(raw_body)
                if isinstance(parsed_body, dict):
                    inner = parsed_body.get("error")
                    body_err = inner if isinstance(inner, dict) else parsed_body
            except ValueError:
                body_err = {}
        elif isinstance(raw_body, dict):
            inner = raw_body.get("error")
            body_err = inner if isinstance(inner, dict) else raw_body

        top_status = str(ev.get("status") or "").strip().lower()
        proj_status = str(proj.get("status") or "").strip().lower()
        res_status = str(res_obj.get("status") or "").strip().lower()
        reason_kind = str(reason_obj.get("kind") or "").strip().lower()

        status_code: int | None = None
        for scope in (err_dict, data_dict, resp_obj, top_resp_obj, body_err, res_err_dict, res_obj, ev):
            for key in ("status", "statusCode", "status_code", "httpStatus", "http_status", "code"):
                sc = _coerce_http_status(scope.get(key))
                if sc is not None:
                    status_code = sc
                    break
            if status_code is not None:
                break

        is_err_event = ev_type != "model_retry_scheduled" and (
            bool(err_val)
            or ev_type in ("error", "turn.failed")
            or bool(ev.get("is_error"))
            or status_code is not None
            or top_status in ("failed", "error")
            or proj_status in ("failed", "error")
            or res_status in ("failed", "error")
            or (ev_type == "final" and bool(reason_kind) and reason_kind != "completed")
        )
        is_quota_retry, quota_retry_ms = _extract_retry_quota_signal(ev)
        if quota_fallback is None and is_quota_retry:
            quota_fallback = {
                "found": True,
                "status_code": 429,
                "retry_after_ms": quota_retry_ms,
                "message": "",
                "semantic_text": "model_rate_limited",
                "fallback_name": "model_rate_limited",
                "from_retry_fallback": True,
            }
        if not is_err_event:
            continue

        retry_after_ms: int | None = None
        for scope in (err_dict, data_dict, resp_obj, top_resp_obj, body_err, ev):
            for key in ("retryAfterMs", "retry_after_ms"):
                rm = _coerce_retry_ms(scope.get(key))
                if rm is not None:
                    retry_after_ms = rm
                    break
            if retry_after_ms is not None:
                break

        msg = _provider_error_message(ev)

        # Authoritative semantic fields ONLY (never headers/request bodies/tool payloads)
        semantic_parts: list[str] = []
        for top_key in ("code", "name"):
            top_val = ev.get(top_key)
            if isinstance(top_val, str) and top_val.strip():
                semantic_parts.append(top_val.strip())
        for scope in (err_dict, data_dict, body_err, res_err_dict, reason_obj):
            for key in ("type", "name", "code", "message"):
                val = scope.get(key)
                if isinstance(val, str) and val.strip():
                    semantic_parts.append(val.strip())
        if msg and msg not in semantic_parts:
            semantic_parts.append(msg)
        fallback_name = str(err_dict.get("name") or err_dict.get("code") or data_dict.get("code") or ev.get("code") or "").strip()
        cand = {
            "found": True,
            "status_code": status_code,
            "retry_after_ms": retry_after_ms,
            "message": msg,
            "semantic_text": "\n".join(semantic_parts),
            "fallback_name": fallback_name,
            "from_retry_fallback": False,
        }
        cand_strength = _provider_error_strength(cand)
        if is_quota_retry and cand_strength < 2:
            cand["status_code"] = 429
            if cand["retry_after_ms"] is None:
                cand["retry_after_ms"] = quota_retry_ms
            cand["semantic_text"] = (
                f"{cand['semantic_text']}\nmodel_rate_limited"
                if cand["semantic_text"] else "model_rate_limited"
            )
            if not cand["fallback_name"]:
                cand["fallback_name"] = "model_rate_limited"
            cand_strength = _provider_error_strength(cand)
        if best is None or cand_strength > best_strength:
            chosen_ev = _redact_json_value(ev, pem_state={"in_pem": bool(pem_before)})
            cand["message"] = _provider_error_message(chosen_ev)
            chosen_err = chosen_ev.get("error") if isinstance(chosen_ev.get("error"), dict) else {}
            chosen_data = chosen_err.get("data") if isinstance(chosen_err.get("data"), dict) else {}
            cand["fallback_name"] = str(
                chosen_err.get("name") or chosen_err.get("code") or chosen_data.get("code")
                or chosen_ev.get("code") or ""
            ).strip()
            best = cand
            best_strength = cand_strength
            if best_strength >= 3:
                return best
    if best is not None:
        return best
    if quota_fallback is not None:
        return quota_fallback
    return {
        "found": False,
        "status_code": None,
        "retry_after_ms": None,
        "message": "",
        "semantic_text": "",
        "fallback_name": "",
        "from_retry_fallback": False,
    }


def _extract_retry_quota_signal(obj: dict[str, Any]) -> tuple[bool, int | None]:
    obj_type = str(obj.get("type") or obj.get("event") or "").strip().lower()
    if obj_type in _TOOL_EVENT_TYPES:
        return False, None
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
    if (
        str(payload.get("type") or "").strip().lower() in _TOOL_EVENT_TYPES
        or str(part.get("type") or "").strip().lower() in _TOOL_EVENT_TYPES
    ):
        return False, None

    projection = obj.get("projection") if isinstance(obj.get("projection"), dict) else {}
    reason = obj.get("reason") if isinstance(obj.get("reason"), dict) else {}
    if (
        obj_type == "result"
        and not obj.get("is_error")
        and str(projection.get("status") or "").strip().lower() != "failed"
    ) or (
        obj_type in ("step_finish", "turn.completed", "final")
        and str(reason.get("kind") or "").strip().lower() == "completed"
    ):
        return False, None

    def _retry_ms(scope: dict[str, Any]) -> int | None:
        for key in ("retryAfterMs", "retryDelayMs", "retry_after_ms"):
            retry_ms = _coerce_retry_ms(scope.get(key))
            if retry_ms is not None:
                return retry_ms
        return None

    is_quota_retry = False
    retry_ms: int | None = None

    def _record(quota_hit: bool, scope_retry_ms: int | None) -> None:
        nonlocal is_quota_retry, retry_ms
        if not quota_hit:
            return
        is_quota_retry = True
        if scope_retry_ms is not None and (retry_ms is None or scope_retry_ms > retry_ms):
            retry_ms = scope_retry_ms

    def _model_retry_signal(scope: dict[str, Any]) -> tuple[bool, int | None]:
        quota_hit = (
            str(scope.get("errorCode") or "").strip().lower() == "model_rate_limited"
            or any(_coerce_http_status(scope.get(key)) == 429 for key in ("status", "statusCode", "errorStatus"))
            or any(
                isinstance(scope.get(key), str) and bool(_QUOTA_ERROR.search(scope[key]))
                for key in ("error", "message")
            )
        )
        return quota_hit, _retry_ms(scope) if quota_hit else None

    if obj_type == "model_retry_scheduled":
        _record(*_model_retry_signal(obj))
        if payload:
            _record(*_model_retry_signal(payload))
    elif obj_type == "session.updated" and payload:
        payload_type = str(payload.get("type") or "").strip().lower()
        if payload_type == "model_retry_scheduled" or (
            not payload_type
            and str(payload.get("errorCode") or "").strip().lower() == "model_rate_limited"
        ):
            _record(*_model_retry_signal(payload))

    for scope in (obj, payload):
        meta = scope.get("_meta") if isinstance(scope.get("_meta"), dict) else {}
        zcode = meta.get("zcode") if isinstance(meta.get("zcode"), dict) else {}
        api_retry = zcode.get("apiRetry") if isinstance(zcode.get("apiRetry"), dict) else {}
        if not api_retry:
            continue
        error = api_retry.get("error")
        quota_hit = (
            any(_coerce_http_status(api_retry.get(key)) == 429 for key in ("errorStatus", "statusCode", "status"))
            or (isinstance(error, str) and bool(_QUOTA_ERROR.search(error)))
        )
        _record(quota_hit, _retry_ms(api_retry) if quota_hit else None)

    if obj_type in ("error", "turn.failed") or bool(obj.get("is_error")):
        err_dict = obj.get("error") if isinstance(obj.get("error"), dict) else {}
        error_scopes = [obj]
        if err_dict:
            error_scopes.append(err_dict)
            if isinstance(err_dict.get("data"), dict):
                error_scopes.append(err_dict["data"])
        if isinstance(obj.get("response"), dict):
            error_scopes.append(obj["response"])
        if isinstance(err_dict.get("response"), dict):
            error_scopes.append(err_dict["response"])
        for scope in error_scopes:
            scope_retry_ms = _retry_ms(scope)
            if scope_retry_ms is None:
                continue
            quota_hit = (
                any(
                    _coerce_http_status(scope.get(key)) == 429
                    for key in ("status", "statusCode", "status_code", "httpStatus", "http_status", "code")
                )
                or str(scope.get("errorCode") or "").strip().lower() == "model_rate_limited"
                or any(
                    isinstance(scope.get(key), str) and bool(_QUOTA_ERROR.search(scope[key]))
                    for key in ("message", "code", "name", "type")
                )
            )
            _record(quota_hit, scope_retry_ms if quota_hit else None)
    return is_quota_retry, retry_ms


def _is_complete_json_dict_line(line: str) -> bool:
    s = line.strip()
    if not s.startswith("{"):
        return False
    try:
        return isinstance(json.loads(s), dict)
    except ValueError:
        return False


def _diagnostic_lines_from_tail(tail: str) -> list[str]:
    if not tail:
        return []
    if len(tail) >= _DIAGNOSTIC_TAIL_LIMIT:
        first_line = tail.split("\n", 1)[0]
        if not _is_complete_json_dict_line(first_line):
            if "\n" not in tail:
                return []
            tail = tail.split("\n", 1)[1]
    return [
        line.strip()
        for line in tail.split("\n")
        if line.strip() and not line.lstrip().startswith(("at ", "Traceback (", 'File "'))
    ]


def _is_non_error_log_line(line: str) -> bool:
    return re.match(
        r"^\s*(?:\[(?:warn|warning|info|debug|trace)\]|(?:warn|warning|info|debug|trace)(?::|\s))",
        line,
        re.I,
    ) is not None


def _split_stream_frames(tail: str, *, complete: bool = False) -> tuple[list[Any], list[str], bool]:
    parsed_events: list[Any] = []
    plain_lines: list[str] = []
    has_oversized_error = False
    for kind, value, pem_before in _iter_stream_frames(tail, complete=complete):
        if kind in ("json", "signal") and isinstance(value, dict):
            parsed_events.append((value, pem_before))
        elif kind == "oversized_error":
            has_oversized_error = True
        elif (
            kind == "plain"
            and not _is_non_error_log_line(value)
            and not re.search(r'["\]]\s*[}\]]+\s*$', value)
        ):
            plain_lines.append(value)
    return parsed_events, plain_lines, has_oversized_error


def _split_stream_lines(tail: str, *, complete: bool = False) -> tuple[list[Any], list[str]]:
    """Separate logical provider events from filtered plain diagnostic text."""
    parsed_events, plain_lines, _ = _split_stream_frames(tail, complete=complete)
    return parsed_events, plain_lines


def _provider_error_strength(info: dict[str, Any]) -> int:
    if not info["found"]:
        return 0
    if info["status_code"] in (401, 403, 429):
        return 3
    if _QUOTA_ERROR.search(info["semantic_text"]) or _AUTH_ERROR.search(info["semantic_text"]):
        return 2
    return 1


def _pick_authoritative_error_info(
    stdout_events: list[dict[str, Any]], stderr_events: list[dict[str, Any]],
) -> dict[str, Any]:
    stdout_info = _extract_provider_error_info(stdout_events)
    stderr_info = _extract_provider_error_info(stderr_events)
    stdout_explicit = stdout_info["found"] and not stdout_info.get("from_retry_fallback")
    stderr_explicit = stderr_info["found"] and not stderr_info.get("from_retry_fallback")
    if stdout_explicit and stderr_explicit:
        if _provider_error_strength(stdout_info) >= _provider_error_strength(stderr_info):
            return stdout_info
        return stderr_info
    if stdout_explicit:
        return stdout_info
    if stderr_explicit:
        return stderr_info
    if _provider_error_strength(stdout_info) >= _provider_error_strength(stderr_info):
        return stdout_info
    return stderr_info


def _classify_provider_streams(
    stdout_events: list[dict[str, Any]], stderr_events: list[dict[str, Any]],
    stdout_plain: list[str], stderr_plain: list[str], info: dict[str, Any] | None = None,
) -> str | None:
    if info is None:
        info = _pick_authoritative_error_info(stdout_events, stderr_events)
    if info["found"] and not info.get("from_retry_fallback"):
        if info["status_code"] == 429:
            return "headless_quota_exceeded"
        if info["status_code"] in (401, 403):
            return "headless_auth_failed"
        if _QUOTA_ERROR.search(info["semantic_text"]):
            return "headless_quota_exceeded"
        if _AUTH_ERROR.search(info["semantic_text"]):
            return "headless_auth_failed"
    has_plain_other_http_error = False
    for source in ("\n".join(stdout_plain), "\n".join(stderr_plain)):
        if not source:
            continue
        if _QUOTA_ERROR.search(source):
            return "headless_quota_exceeded"
        if _AUTH_ERROR.search(source):
            return "headless_auth_failed"
        if _PLAIN_OTHER_HTTP_ERROR.search(source):
            has_plain_other_http_error = True
    if has_plain_other_http_error:
        return None
    if info["found"] and info.get("from_retry_fallback"):
        return "headless_quota_exceeded"
    return None


def is_quota_signal_in_tails(stdout_tail: str, stderr_tail: str) -> bool:
    """Pure quota/429 classifier shared with historical telemetry (excludes tool events & bare numbers)."""
    stdout_events, stdout_plain = _split_stream_lines(stdout_tail)
    stderr_events, stderr_plain = _split_stream_lines(stderr_tail)
    return _classify_provider_streams(
        stdout_events, stderr_events, stdout_plain, stderr_plain,
    ) == "headless_quota_exceeded"


def _cli_failure(
    stdout_events: list[dict[str, Any]], stderr_events: list[dict[str, Any]],
    stdout_plain: list[str], stderr_plain: list[str], fallback: str, summary: str,
    info: dict[str, Any], *, stdout_tail: str = "", stderr_tail: str = "",
) -> tuple[str, str]:
    message = info["message"]
    detail = message.strip() if isinstance(message, str) else ""
    if not detail or detail == "非代码任务执行失败":
        safe_plain: list[str] = []
        for tail in (stderr_tail, stdout_tail):
            for raw_line in tail.split("\n"):
                candidate = raw_line.strip()
                if not candidate or candidate == _UNPARSEABLE_JSON_MARKER:
                    continue
                if candidate.startswith(("{", "[")):
                    if candidate.startswith("{"):
                        continue
                    try:
                        if isinstance(json.loads(candidate), (list, dict)):
                            continue
                    except ValueError:
                        pass
                if _is_non_error_log_line(candidate):
                    continue
                if candidate.startswith(("at ", "Traceback (", 'File "')):
                    continue
                safe_plain.append(candidate)
        detail = safe_plain[0] if safe_plain else ""
    if not detail:
        detail = str(info["fallback_name"] or summary or "")

    # Never overwrite already-classified specific reasons (e.g. headless_tool_permission_denied / headless_sandbox_failed).
    can_reclassify = fallback == "headless_cli_failed" or fallback.startswith("headless_cli_exit_")
    if can_reclassify:
        classified = _classify_provider_streams(
            stdout_events, stderr_events, stdout_plain, stderr_plain, info,
        )

        if classified == "headless_quota_exceeded":
            fallback = "headless_quota_exceeded"
            diagnostics = "\n".join(p for p in (
                info["semantic_text"], "\n".join(stdout_plain), "\n".join(stderr_plain),
            ) if p)
            hint = _RESET_HINT.search(diagnostics)
            retry_ms = info["retry_after_ms"]
            if retry_ms is None:
                m_retry = re.search(r"""retryAfterMs["']?\s*[:=]\s*["']?([0-9]{1,15})\b""", diagnostics, re.I)
                if m_retry:
                    retry_ms = int(m_retry[1])
            if hint:
                detail = hint.group().strip()
            elif retry_ms is not None:
                detail = f"建议 {(retry_ms + 999) // 1000}s 后重试，{detail}".rstrip("，")
            detail = "订阅额度或速率受限 (429)：" + (detail or "请稍后重试")
        elif classified == "headless_auth_failed":
            fallback = "headless_auth_failed"
            detail = "认证或凭据失效：" + (detail or "请检查登录状态或 API Key")

    if not detail.strip() or detail.strip() == "非代码任务执行失败":
        detail = (f"CLI 非零退出 ({fallback.rsplit('_', 1)[-1]})" if fallback.startswith("headless_cli_exit_")
                  else "CLI 未返回有效的完成结果")
    detail = _head_tail_truncate(detail, _REDACT_INPUT_LIMIT)
    return fallback, " ".join(redact_secrets_only(detail).split())[:220]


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
    on_proc_meta: Callable[[dict[str, Any]], None] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    adapter: Any | None = None,
    prompt_sections: PromptSections | None = None,
    read_only: bool = False,
) -> WorkerRunOutcome:
    if cli is None or not cli.configured or not cli.exe:
        return WorkerRunOutcome(completed=False, reason_code="headless_launch_failed")
    pinned_adapter = adapter if adapter is not None else get_registry().get(cli.role)
    if pinned_adapter is None:
        return WorkerRunOutcome(completed=False, reason_code="headless_launch_failed")
    adapter = pinned_adapter
    timeout_limit = max(60, int(timeout_seconds))
    active_grace_limit = min(900, max(0, 2700 - timeout_limit))
    effective_hard_timeout = min(3600, timeout_limit + active_grace_limit)

    caps = adapter.capabilities
    needs_clean_cwd = False
    clean_cwd_hook = getattr(adapter, "needs_clean_launch_cwd", None)
    if callable(clean_cwd_hook):
        accepts_ro = False
        try:
            hk_params = inspect.signature(clean_cwd_hook).parameters
            accepts_ro = "read_only" in hk_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in hk_params.values()
            )
        except (TypeError, ValueError):
            accepts_ro = False
        if accepts_ro:
            needs_clean_cwd = bool(clean_cwd_hook(workspace, read_only=bool(read_only)))
        else:
            needs_clean_cwd = bool(clean_cwd_hook(workspace))

    target_workspace = Path(workspace).resolve() if needs_clean_cwd else workspace
    eff_prompt = prompt
    eff_sections = prompt_sections
    extra_mandatory: list[str] | None = None
    if needs_clean_cwd:
        anchor_block = _build_isolated_cwd_anchor(target_workspace)
        if eff_sections is not None:
            eff_sections = PromptSections(
                header=_normalize_isolated_header(eff_sections.header, target_workspace),
                summary_prefix=eff_sections.summary_prefix,
                summary_body=eff_sections.summary_body,
                mandatory_blocks=(anchor_block, *eff_sections.mandatory_blocks),
                optional_blocks=eff_sections.optional_blocks,
                mention_header=eff_sections.mention_header,
                mention_items=eff_sections.mention_items,
            )
            eff_prompt = eff_sections.render()
        else:
            eff_prompt = f"{anchor_block}\n\n{prompt}" if prompt else anchor_block
            extra_mandatory = [anchor_block]

    try:
        argv, transmitted_prompt, actual_prompt_bytes, transmitted_mention_ids = _fit_win32_cmdline_structured(
            cli,
            workspace=target_workspace,
            prompt=eff_prompt,
            model=model,
            effort=effort,
            resume_session_id=resume_session_id,
            timeout_seconds=effective_hard_timeout,
            adapter=adapter,
            mandatory_blocks=extra_mandatory,
            prompt_sections=eff_sections,
            read_only=bool(read_only),
        )
    except PromptBudgetExceededError as exc:
        return WorkerRunOutcome(
            completed=False,
            reason_code="prompt_budget_exceeded",
            summary=str(exc),
            forward_bytes=0,
            attempted_forward_bytes=len(eff_prompt.encode("utf-8")),
            transmitted_prompt="",
            transmitted_mention_ids=[],
        )
    env = adapter.build_env(build_base_child_env(), effort=effort, cli_info=cli)
    out_limit = int(caps.output_limit_bytes)
    started = time.monotonic()
    last_stats = {"cpu": 0.0, "bytes": 0, "fs": 0}
    activity_lock = threading.Lock()
    live_activity: dict[str, Any] = {
        "phase": "thinking",
        "currentAction": "启动中",
        "toolCallCount": 0,
        "lastEventAt": None,
    }
    pid_reported = {"done": False}
    early_done_at: list[float | None] = [None]
    early_done_provisional = [False]
    early_stop_requested = {"done": False}
    quota_early_stop: dict[str, Any] = {"triggered": False, "retry_ms": None, "cancelled_by_quota": False}
    waiting_bg = [False]
    stream_state = adapter.new_stream_state()
    stateful_stream = bool(caps.stateful_stream)
    partial_line = [""]
    discarding_oversized = [False]
    max_partial_chars = 2 * 1024 * 1024
    stdout_utf8_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def _inspect_jsonl_candidate(raw_line: str, *, provisional: bool = False) -> tuple[bool, bool]:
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
        if not quota_early_stop["triggered"]:
            is_quota_retry, retry_ms = _extract_retry_quota_signal(event)
            if (
                is_quota_retry
                and retry_ms is not None
                and retry_ms >= _QUOTA_EARLY_STOP_MIN_RETRY_MS
            ):
                quota_early_stop["triggered"] = True
                quota_early_stop["retry_ms"] = retry_ms
        if not provisional:
            try:
                act = adapter.extract_live_activity(event, workspace)
            except Exception:
                act = None
            if act is not None:
                a_phase, a_action, a_tool_delta = act
                with activity_lock:
                    live_activity["phase"] = a_phase
                    if a_action:
                        live_activity["currentAction"] = a_action
                    if a_tool_delta:
                        live_activity["toolCallCount"] = int(live_activity["toolCallCount"]) + int(a_tool_delta)
                    live_activity["lastEventAt"] = time.time()

        is_term, revoke_early, w_bg = adapter.advance_stream_state(stream_state, event, provisional=provisional)
        if is_term and _is_success_terminal_event(event):
            quota_early_stop["triggered"] = False
            quota_early_stop["retry_ms"] = None
        if not provisional:
            waiting_bg[0] = bool(w_bg)
        if revoke_early:
            if not provisional:
                early_done_at[0] = None
                early_done_provisional[0] = False
            return False, False
        if is_term:
            if early_done_at[0] is None:
                early_done_at[0] = time.monotonic()
                early_done_provisional[0] = provisional
            elif not provisional:
                early_done_provisional[0] = False
            waiting_bg[0] = False
            return ((not stateful_stream) and not early_done_provisional[0]), True
        return False, False

    def _output_cb(label: str, chunk: bytes) -> None:
        if label != "stdout":
            return
        if early_done_at[0] is not None and not early_done_provisional[0] and not stateful_stream:
            return
        decoded = stdout_utf8_dec.decode(chunk, final=False)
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
        if quota_early_stop["triggered"]:
            quota_early_stop["cancelled_by_quota"] = True
            return True
        done_at = early_done_at[0]
        if done_at is not None and time.monotonic() - done_at >= 5.0:
            early_stop_requested["done"] = True
            return True
        return False

    run_token = uuid.uuid4().hex
    if env is None:
        env = dict(os.environ)
    else:
        env = dict(env)
    env["TEAMUP_RUN_TOKEN"] = run_token

    isolated_cwd: Path | None = None
    launch_cwd = target_workspace
    if needs_clean_cwd:
        isolated_cwd = Path(tempfile.mkdtemp(prefix="teamup-cwd-")).resolve()
        if os.name != "nt":
            try:
                os.chmod(isolated_cwd, 0o700)
            except OSError:
                pass
        launch_cwd = isolated_cwd

    def _meta_workspace_fields() -> dict[str, Any]:
        if isolated_cwd is not None:
            return {"workspace": str(launch_cwd), "targetWorkspace": str(target_workspace)}
        return {"workspace": str(workspace)}

    drain_unverified = False
    try:
        if on_proc_meta is not None:
            last_launch_err: Exception | None = None
            launch_saved = False
            for _attempt in range(3):
                try:
                    on_proc_meta({
                        "state": "launching",
                        "runToken": run_token,
                        **_meta_workspace_fields(),
                        "phase": "worker",
                    })
                    launch_saved = True
                    break
                except Exception as exc:
                    last_launch_err = exc
                    if getattr(exc, "code", "") == "dispatch_already_cancelled":
                        break
                    time.sleep(0.05)
            if not launch_saved:
                raise JobLaunchUnstarted(
                    f"failed to persist pre-launch worker state before spawn: {last_launch_err}"
                ) from last_launch_err

        def _progress_cb(info: dict[str, Any]) -> None:
            if info.get("pid") and not pid_reported["done"]:
                pid_val = int(info["pid"])
                pgid_val = int(info["pgid"]) if info.get("pgid") else (pid_val if os.name != "nt" else None)
                meta_payload: dict[str, Any] = {
                    "state": "running",
                    "pid": pid_val,
                    "pgid": pgid_val,
                    "sid": pgid_val,
                    "runToken": str(info.get("runToken") or run_token),
                    **_meta_workspace_fields(),
                    "phase": "worker",
                    "transmittedPrompt": transmitted_prompt,
                    **({"transmittedMentionIds": list(transmitted_mention_ids)} if transmitted_mention_ids is not None else {}),
                }
                if info.get("startTicks") is not None:
                    meta_payload["startTicks"] = int(info["startTicks"])
                if on_proc_meta is not None:
                    try:
                        on_proc_meta(meta_payload)
                        pid_reported["done"] = True
                    except Exception:
                        # Leave pid_reported["done"] = False so subsequent ticks retry atomic registration
                        pass
                elif on_pid is not None:
                    try:
                        on_pid(pid_val)
                        pid_reported["done"] = True
                    except Exception:
                        pass
                else:
                    pid_reported["done"] = True
            last_stats["cpu"] = round(float(info.get("cpuSeconds") or last_stats["cpu"]), 1)
            last_stats["bytes"] = int(info.get("outputBytes") or last_stats["bytes"])
            last_stats["fs"] = int(info.get("fsChanges") or last_stats["fs"])
            if on_progress:
                with activity_lock:
                    act_snap = dict(live_activity)
                payload: dict[str, Any] = {
                    "elapsedSec": round(time.monotonic() - started, 1),
                    "cpuSeconds": last_stats["cpu"],
                    "outputBytes": last_stats["bytes"],
                    "fsChanges": last_stats["fs"],
                    "lastActivityAt": info.get("lastActivityAt"),
                    "lastTool": act_snap.get("currentAction") or info.get("lastTool") or "",
                    "phase": act_snap.get("phase") or "thinking",
                    "currentAction": act_snap.get("currentAction") or "",
                    "toolCallCount": int(act_snap.get("toolCallCount") or 0),
                    "lastEventAt": act_snap.get("lastEventAt"),
                }
                if info.get("timeoutGraceActive") is True:
                    payload["timeoutGraceActive"] = True
                    payload["graceRemainingSec"] = info.get("graceRemainingSec")
                    if (
                        payload["phase"] not in _EXPLICIT_TOOL_PHASES
                        or not payload["currentAction"]
                    ):
                        payload["currentAction"] = "活跃顺延中"
                        payload["lastTool"] = "活跃顺延中"
                on_progress(payload)

        try:
            res = run_headless_process(
                argv,
                launch_cwd,
                timeout=timeout_limit,
                stall_timeout=int(caps.stall_timeout_sec),
                no_fs_change_timeout=None,
                output_limit=out_limit,
                env=env,
                use_default_desktop=bool(caps.use_default_desktop),
                ignore_stderr_activity=bool(caps.ignore_stderr_activity),
                is_waiting_background=lambda: waiting_bg[0],
                on_output=_output_cb,
                on_progress=_progress_cb,
                cancelled=_cancelled,
                active_grace_seconds=active_grace_limit,
                grace_idle_timeout=90.0,
            )
        except JobLaunchUnstarted:
            if on_proc_meta is not None:
                try:
                    on_proc_meta({
                        "state": "drained",
                        "runToken": run_token,
                        **_meta_workspace_fields(),
                        "phase": "worker",
                    })
                except Exception:
                    pass
            raise
        except JobDrainUnverified:
            drain_unverified = True
            raise

        if on_proc_meta is not None:
            try:
                on_proc_meta({
                    "state": "drained",
                    "runToken": run_token,
                    **_meta_workspace_fields(),
                    "phase": "worker",
                })
            except Exception:
                pass
    finally:
        if isolated_cwd is not None and not drain_unverified:
            try:
                safe_remove_tree_no_follow(isolated_cwd)
            except Exception:
                pass

    stdout_bytes = res.stdout or b""
    stderr_bytes = res.stderr or b""
    parsed_ok, sid, actual_model, raw_summary = adapter.parse_output(stdout_bytes)
    external_cancelled = bool(cancel_check and cancel_check())
    quota_cancel_fired = bool(quota_early_stop["cancelled_by_quota"] or quota_early_stop["triggered"])
    quota_early_stopped = (
        res.status == "cancelled"
        and quota_cancel_fired
        and not external_cancelled
    )
    quota_succeeded = (
        quota_early_stopped
        and parsed_ok
        and _stream_has_confirmed_terminal_success(adapter, stdout_bytes)
    )
    if quota_succeeded:
        quota_early_stop["triggered"] = False
        quota_early_stop["retry_ms"] = None
        quota_early_stopped = False
    early_stopped = (
        res.status == "cancelled"
        and not external_cancelled
        and not quota_early_stopped
        and (early_stop_requested["done"] or quota_succeeded)
    )
    if quota_early_stopped:
        status = "exited"
        exit_code = 1
    else:
        status = "exited" if early_stopped else res.status
        exit_code = 0 if early_stopped else res.exit_code
    elapsed = round(time.monotonic() - started, 1)
    out_bytes = max(last_stats["bytes"], len(stdout_bytes) + len(stderr_bytes))
    stdout_tail = _redacted_stream_tail(stdout_bytes)
    stderr_tail = _redacted_stream_tail(stderr_bytes)
    if not actual_model and model and caps.model_override:
        actual_model = str(model).strip()
    summary = clean_worker_summary(redact_secrets_only(
        _head_tail_truncate(raw_summary, _REDACT_INPUT_LIMIT),
    )) if raw_summary else ""
    attempted_fwd = actual_prompt_bytes
    launched_ok = status in ("exited", "timeout", "timed_out", "stalled", "output_limit", "cancelled")
    fwd_bytes = attempted_fwd if launched_ok else 0
    try:
        usage_records = adapter.extract_usage_records(
            stdout_bytes,
            model=actual_model,
            purpose="implement",
            forward_bytes=fwd_bytes,
        )
    except Exception:
        usage_records = [
            UsageRecord(
                call_id="call-1",
                turn=1,
                role=cli.role,
                model=actual_model,
                purpose="implement",
                granularity="call",
                source="unknown",
                precision="unknown",
                forward_bytes=fwd_bytes,
                unknown_reason="usage_extractor_error",
            )
        ]

    if status == "cancelled":
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="task_cancelled",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
            forward_bytes=fwd_bytes, attempted_forward_bytes=attempted_fwd, transmitted_prompt=transmitted_prompt, usage_records=usage_records,
        )
    if status in ("timeout", "timed_out"):
        limit = f"{timeout_limit}s"
        if timeout_limit % 60 == 0:
            limit = f"{timeout_limit // 60} 分钟 ({limit})"
        size = f"{out_bytes / (1024 ** 2):.1f} MB" if out_bytes >= 1024 ** 2 else f"{out_bytes} 字节"
        if elapsed > timeout_limit + 5:
            summary = (f"已运行 {elapsed:g}s，达到本卡软超时上限 {limit} 后经活跃顺延仍未完成"
                       f"（已触达静默或顺延硬顶，累计输出 {size}），建议拆分卡片或调大 timeoutSeconds")
        else:
            summary = (f"已运行 {elapsed:g}s，达到本卡 {limit} 超时上限（累计输出 {size}），"
                       "建议拆分卡片或调大 timeoutSeconds")
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_timed_out",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
            forward_bytes=fwd_bytes, attempted_forward_bytes=attempted_fwd, transmitted_prompt=transmitted_prompt, usage_records=usage_records,
        )
    if status == "stalled":
        summary = f"已运行 {elapsed:g}s，CLI 长时间静默无活动（累计输出 {out_bytes} 字节）"
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_stalled",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
            forward_bytes=fwd_bytes, attempted_forward_bytes=attempted_fwd, transmitted_prompt=transmitted_prompt, usage_records=usage_records,
        )
    if status == "output_limit":
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_output_limit",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
            forward_bytes=fwd_bytes, attempted_forward_bytes=attempted_fwd, transmitted_prompt=transmitted_prompt, usage_records=usage_records,
        )
    if status != "exited":
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_launch_failed",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
            forward_bytes=0, attempted_forward_bytes=attempted_fwd, transmitted_prompt="", usage_records=usage_records,
        )

    stdout_events, stdout_plain, stdout_oversized_error = _split_stream_frames(
        stdout_bytes.decode("utf-8", errors="replace"), complete=True,
    )
    if quota_early_stopped:
        retry_ms = quota_early_stop.get("retry_ms")
        stdout_events.append((
            {
                "type": "error",
                "status": 429,
                "message": "model_rate_limited",
                **({"retryAfterMs": retry_ms} if retry_ms is not None else {}),
            },
            False,
        ))
    stderr_events, stderr_plain, stderr_oversized_error = _split_stream_frames(
        stderr_bytes.decode("utf-8", errors="replace"), complete=True,
    )
    raw_events = stdout_events
    stderr_plain_failure = (
        _classify_provider_streams([], [], [], stderr_plain)
        if exit_code == 0 and not parsed_ok
        else None
    )
    stderr_has_authoritative_error = (
        exit_code == 0
        and not parsed_ok
        and (
            _extract_provider_error_info(stderr_events)["found"]
            or stderr_plain_failure in ("headless_quota_exceeded", "headless_auth_failed")
            or stderr_oversized_error
        )
    )
    if (
        exit_code != 0
        or ((raw_events or early_stopped or stdout_oversized_error) and not parsed_ok)
        or stderr_has_authoritative_error
    ):
        err_info = _pick_authoritative_error_info(stdout_events, stderr_events)
        diag_parts = [err_info["semantic_text"], "\n".join(stdout_plain), "\n".join(stderr_plain)]
        combined_low = "\n".join(p for p in diag_parts if p).lower()
        has_http_status = bool(_HTTP_STATUS_TEXT_RE.search("\n".join(diag_parts)))
        if exit_code != 0 and ("windows-acl workspace grant failed" in combined_low or ("mxc" in combined_low and "0xc0000142" in combined_low)):
            rc = "headless_sandbox_failed"
        elif exit_code != 0 and (
            "tool call denied" in combined_low
            or (
                "permission denied" in combined_low
                and _provider_error_strength(err_info) < 2
                and not has_http_status
            )
        ):
            rc = "headless_tool_permission_denied"
        else:
            rc = f"headless_cli_exit_{exit_code}" if (exit_code or 0) > 0 else "headless_cli_failed"
        rc, summary = _cli_failure(
            stdout_events, stderr_events, stdout_plain, stderr_plain, rc, summary, err_info,
            stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code=rc,
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
            early_stopped=early_stopped,
            forward_bytes=fwd_bytes, attempted_forward_bytes=attempted_fwd, transmitted_prompt=transmitted_prompt,
            transmitted_mention_ids=list(transmitted_mention_ids) if transmitted_mention_ids is not None else None,
            usage_records=usage_records,
        )

    return WorkerRunOutcome(
        completed=True, exit_code=0, reason_code="completed",
        session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
        elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
        fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        early_stopped=early_stopped,
        forward_bytes=fwd_bytes, attempted_forward_bytes=attempted_fwd, transmitted_prompt=transmitted_prompt,
        transmitted_mention_ids=list(transmitted_mention_ids) if transmitted_mention_ids is not None else None,
        usage_records=usage_records,
    )
