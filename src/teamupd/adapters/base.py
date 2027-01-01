"""Base `CliAdapter` protocol, capability schema, and shared sanitized activity helpers."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
from typing import Any

from trisession.readable_diff import redact_secrets_only

from .. import BUILTIN_PULL_ROLES
from ..cli_versions import detect_cli_version
from ..env_sync import strip_parent_agent_session_env


_ROLE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_RESERVED_ROLE_IDS = frozenset((
    "user", "lead", "coordinator", "system", "all", "default", "none", "worker", "advisor",
    *BUILTIN_PULL_ROLES,
))

_TEST_CMD_RE = re.compile(
    r"(?i)\b(?:pytest|tsc|vitest|jest|mocha|unittest|mypy|ruff|eslint|cargo\s+test|go\s+test|npm\s+test|pnpm\s+test|node\s+--check)\b"
)
_READ_TOOL_RE = re.compile(r"(?i)(?:read|view|cat|grep|glob|find|search|list|ls|outline|ripgrep)")
_EDIT_TOOL_RE = re.compile(r"(?i)(?:edit|write|replace|patch|apply|create|delete|str_replace|multi_edit|update_file)")
_CMD_TOOL_RE = re.compile(r"(?i)(?:bash|shell|run|exec|command|powershell|terminal|cmd)")
_AUTH_HEADER_RE = re.compile(
    r"""(?i)(authorization\s*:\s*)(?:[A-Za-z0-9._-]+\s+(?:"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$)|[^\s'"`,;]+)|"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$))"""
)
_HYPHEN_SECRET_HEADER_RE = re.compile(
    r"""(?i)(\b(?:x-api-key|api-key|x-auth-token|x-secret-key|x-access-token|cookie|set-cookie)\s*:\s*)(?:"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$)|[^\r\n;'"]+)"""
)
_CLI_SECRET_FLAG_RE = re.compile(
    r"""(?i)((?:--?(?:token|api[-_]?key|password|passwd|secret|auth)|-u|--user)(?:\s*=|\s+))(?:"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$)|[^\s'"`,;]+)"""
)
_KNOWN_SAFE_CMD_PROGS = frozenset((
    "pytest", "python", "python3", "tsc", "node", "npm", "pnpm", "yarn",
    "vitest", "jest", "mocha", "ruff", "mypy", "eslint", "flake8",
    "git", "cargo", "go", "curl", "rg", "grep", "ls", "dir", "cp", "mv",
))

_DROP_ENV_KEYS = (
    "ELECTRON_RUN_AS_NODE",
    "NODE_OPTIONS",
    "NODE_EXTRA_CA_CERTS",
    "NODE_V8_COVERAGE",
    "PYTHONSTARTUP",
    "PYTHONPATH",
    "ELECTRON_NO_ASAR",
)


def is_valid_role_id(role: str) -> bool:
    s = str(role or "").strip().lower()
    return bool(_ROLE_ID_RE.fullmatch(s)) and s not in _RESERVED_ROLE_IDS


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
class UsageRecord:
    """Honest per-call (or session-summary) model usage record without storing prompt/secret bodies."""
    call_id: str = "call-1"
    turn: int = 1
    role: str = ""
    model: str = ""
    purpose: str = "implement"
    input_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    output_tokens: int | None = None
    input_includes_cache: bool | None = None
    is_cumulative: bool = False
    granularity: str = "call"  # "call" | "session_summary" | "unknown"
    source: str = "unknown"    # "cli_jsonl" | "api_receipt" | "calibrated" | "unknown"
    precision: str = "unknown"  # "exact" | "estimated" | "unknown"
    cost_amount: float | None = None
    cost_currency: str = ""
    forward_bytes: int | None = None
    unknown_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "callId": self.call_id,
            "turn": int(self.turn),
            "role": self.role,
            "model": self.model,
            "purpose": self.purpose,
            "inputTokens": self.input_tokens,
            "cacheReadTokens": self.cache_read_tokens,
            "cacheWriteTokens": self.cache_write_tokens,
            "outputTokens": self.output_tokens,
            "inputIncludesCache": self.input_includes_cache,
            "isCumulative": bool(self.is_cumulative),
            "granularity": self.granularity,
            "source": self.source,
            "precision": self.precision,
            "costAmount": self.cost_amount,
            "costCurrency": self.cost_currency,
            "forwardBytes": self.forward_bytes,
            "unknownReason": self.unknown_reason,
        }


def _strict_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int) and val >= 0:
        return val
    return None


def _strict_nonneg_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        if math.isfinite(f) and f >= 0.0:
            return f
    return None


def _sanitize_usage_meta(val: Any, max_len: int = 80) -> str:
    txt = redact_secrets_only(str(val or "").strip()).replace("\r", " ").replace("\n", " ")
    return txt[:max_len]


_ERROR_STATE_VALUES = frozenset((
    "error",
    "error_during_execution",
    "failed",
    "failure",
    "timeout",
    "timed_out",
    "cancelled",
    "canceled",
))


def _has_error_payload(val: Any) -> bool:
    if val is None or val is False:
        return False
    if isinstance(val, str):
        return bool(val.strip())
    if isinstance(val, (list, tuple, dict, set, frozenset)):
        return len(val) > 0
    return bool(val)


def _is_error_usage_event(ev: dict[str, Any], ev_type: str) -> bool:
    """Return True when a JSONL event explicitly reports an error/failed CLI response."""
    raw_is_err = ev.get("is_error")
    if (
        raw_is_err is True
        or raw_is_err == 1
        or (isinstance(raw_is_err, str) and raw_is_err.strip().lower() in ("true", "1"))
        or ev_type in ("error", "turn.failed")
    ):
        return True
    for field in ("subtype", "status"):
        val = ev.get(field)
        if isinstance(val, str):
            norm = val.strip().lower()
            if norm in _ERROR_STATE_VALUES or norm.startswith("error_") or norm.startswith("error-"):
                return True
    if (
        _has_error_payload(ev.get("errors"))
        or _has_error_payload(ev.get("errors_info"))
        or _has_error_payload(ev.get("errorsInfo"))
    ):
        return True
    if _has_error_payload(ev.get("error")):
        return True
    msg = ev.get("message")
    return isinstance(msg, dict) and _has_error_payload(msg.get("error"))


def _is_all_zero_usage_event(
    total_input: int | None,
    cache_read: int | None,
    cache_write: int | None,
    output_tokens: int | None,
    raw_cost: float | None,
) -> bool:
    return (
        total_input == 0
        and output_tokens == 0
        and cache_read in (0, None)
        and cache_write in (0, None)
        and raw_cost in (0, 0.0, None)
    )


def extract_usage_from_jsonl_events(
    events: list[dict[str, Any]],
    *,
    role: str,
    model: str = "",
    purpose: str = "implement",
    forward_bytes: int | None = None,
) -> list[UsageRecord]:
    """Extract deduplicated per-call usage from JSONL CLI events; never coerces missing/conflicting fields to 0."""
    by_key: dict[tuple[str, int], UsageRecord] = {}
    turn_seq = 0
    has_per_call = False
    _CALL_COMPLETE_TYPES = frozenset(("turn.completed", "turn_completed", "message_stop", "response.completed"))
    open_anthropic_msg_has_usage = False
    # Pass 1: parse & deduplicate by (call_id, turn_no) BEFORE computing cumulative deltas,
    # so replayed events (e.g. a, b, b, c) never corrupt cumulative baselines.
    raw_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    call_id_to_turn: dict[str, int] = {}

    for ev in events:
        if not isinstance(ev, dict):
            continue
        turn_seq_before = turn_seq
        open_anthropic_before = open_anthropic_msg_has_usage
        ev_type = str(ev.get("type") or ev.get("event") or "").strip().lower()
        usage = ev.get("usage")
        part_obj = ev.get("part")
        is_opencode_step = False
        if not isinstance(usage, dict):
            if ev_type in ("step_finish", "step.finish") and isinstance(part_obj, dict) and isinstance(part_obj.get("tokens"), dict):
                usage = part_obj.get("tokens")
                is_opencode_step = True
            else:
                msg = ev.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                    usage = msg.get("usage")
                else:
                    resp_obj = ev.get("response")
                    if isinstance(resp_obj, dict) and isinstance(resp_obj.get("usage"), dict):
                        usage = resp_obj.get("usage")
                    else:
                        result = ev.get("result")
                        if isinstance(result, dict) and isinstance(result.get("usage"), dict):
                            usage = result.get("usage")

        raw_call_id = _sanitize_usage_meta(
            ev.get("call_id")
            or ev.get("callId")
            or ev.get("turn_id")
            or ev.get("response_id")
            or (ev.get("response", {}).get("id") if isinstance(ev.get("response"), dict) else "")
            or ev.get("message_id")
            or (ev.get("message", {}).get("id") if isinstance(ev.get("message"), dict) else "")
            or (part_obj.get("id") or part_obj.get("messageID") if is_opencode_step and isinstance(part_obj, dict) else "")
            or "",
            64,
        )
        if not raw_call_id and ev_type == "status" and str(ev.get("phase") or "").strip().lower() == "step_end":
            t_v = ev.get("turn")
            s_v = ev.get("step")
            if (
                isinstance(t_v, int) and not isinstance(t_v, bool) and t_v >= 0
                and isinstance(s_v, int) and not isinstance(s_v, bool) and s_v >= 0
            ):
                raw_call_id = f"turn-{t_v}-step-{s_v}"

        # Even if a call-completion event omits `usage`, record it as an explicit unknown call so coverage X/Y stays honest!
        if not isinstance(usage, dict):
            if ev_type == "message_stop" and open_anthropic_msg_has_usage:
                open_anthropic_msg_has_usage = False
                continue
            if ev_type in _CALL_COMPLETE_TYPES:
                if ev_type == "message_stop":
                    open_anthropic_msg_has_usage = False
                raw_turn_u = ev.get("turn")
                if isinstance(raw_turn_u, int) and not isinstance(raw_turn_u, bool) and raw_turn_u > 0:
                    t_no = raw_turn_u
                elif raw_call_id and raw_call_id in call_id_to_turn:
                    t_no = call_id_to_turn[raw_call_id]
                else:
                    turn_seq += 1
                    t_no = turn_seq
                c_id = raw_call_id or f"turn-{t_no}"
                if raw_call_id:
                    call_id_to_turn.setdefault(raw_call_id, t_no)
                if (c_id, t_no) not in raw_by_key:
                    raw_by_key[(c_id, t_no)] = {
                        "call_id": c_id,
                        "turn": t_no,
                        "model": _sanitize_usage_meta(ev.get("model") or model or "", 80),
                        "is_session_summary": False,
                        "ev_is_cumulative": bool(ev.get("is_cumulative") is True or ev.get("cumulative") is True),
                        "ev_type": ev_type,
                        "total_input": None,
                        "cache_read": None,
                        "cache_write": None,
                        "output_tokens": None,
                        "input_includes_cache": None,
                        "raw_cost": None,
                        "currency": "",
                        "unknown_reason": "usage_missing_on_call",
                        "missing_usage_dict": True,
                    }
                    has_per_call = True
            continue
        if ev_type in ("message_start", "message_delta"):
            open_anthropic_msg_has_usage = True
        elif ev_type == "message_stop":
            open_anthropic_msg_has_usage = False

        is_delta = "delta" in ev_type
        is_session_summary = bool(
            ev.get("session_summary") is True
            or ev.get("is_session_summary") is True
            or ev_type in ("session.summary", "session_summary")
            or (ev_type == "result" and (
                has_per_call
                or (isinstance(ev.get("num_turns"), int) and not isinstance(ev.get("num_turns"), bool))
                or bool(ev.get("is_cumulative"))
            ))
        )
        raw_turn = ev.get("turn")
        if isinstance(raw_turn, int) and not isinstance(raw_turn, bool) and raw_turn > 0:
            turn_no = raw_turn
        else:
            if is_session_summary:
                turn_no = max(1, turn_seq)
            elif raw_call_id:
                if raw_call_id in call_id_to_turn:
                    turn_no = call_id_to_turn[raw_call_id]
                else:
                    turn_no = max(1, turn_seq) if turn_seq > 0 else 1
            elif is_delta:
                turn_no = max(1, turn_seq) if turn_seq > 0 else 1
            else:
                turn_seq += 1
                turn_no = turn_seq
        call_id = raw_call_id or ("session-summary" if is_session_summary else f"turn-{turn_no}")

        ev_model = _sanitize_usage_meta(
            ev.get("model")
            or (ev.get("message", {}).get("model") if isinstance(ev.get("message"), dict) else "")
            or model
            or "",
            80,
        )

        # Detect Anthropic-style vs OpenAI-style token accounting explicitly.
        # Inspect BOTH input_tokens_details and prompt_tokens_details independently (never short-circuit with `or`).
        has_anthropic_cache = (
            "cache_read_input_tokens" in usage
            or "cache_creation_input_tokens" in usage
        )
        in_details = usage.get("input_tokens_details")
        pr_details = usage.get("prompt_tokens_details")
        has_openai_cache = (
            "cached_input_tokens" in usage
            or "cached_tokens" in usage
            or "cache_read_tokens" in usage
            or (isinstance(in_details, dict) and "cached_tokens" in in_details)
            or (isinstance(pr_details, dict) and "cached_tokens" in pr_details)
        )
        has_camel_usage = (
            not is_opencode_step
            and not has_anthropic_cache
            and not has_openai_cache
            and "input_tokens" not in usage
            and "prompt_tokens" not in usage
            and (
                "inputTokens" in usage
                or "cacheReadTokens" in usage
                or "cacheWriteTokens" in usage
            )
        )

        opencode_cost = part_obj.get("cost") if (is_opencode_step and isinstance(part_obj, dict)) else None
        opencode_cur = (
            (part_obj.get("cost_currency") or part_obj.get("currency"))
            if (is_opencode_step and isinstance(part_obj, dict))
            else ""
        )
        raw_cost = _strict_nonneg_float(
            ev.get("total_cost_usd")
            if ev.get("total_cost_usd") is not None
            else (
                opencode_cost
                if opencode_cost is not None
                else (usage.get("cost_amount") if usage.get("cost_amount") is not None else usage.get("cost_usd"))
            )
        )
        currency = _sanitize_usage_meta(
            ev.get("cost_currency")
            or opencode_cur
            or usage.get("cost_currency")
            or ("USD" if (ev.get("total_cost_usd") is not None or usage.get("cost_usd") is not None or opencode_cost is not None) else ""),
            12,
        ).upper()
        if raw_cost is None:
            currency = ""

        ev_is_cumulative = bool(ev.get("is_cumulative") is True or ev.get("cumulative") is True)

        if has_anthropic_cache and has_openai_cache:
            raw_by_key[(call_id, turn_no)] = {
                "call_id": call_id,
                "turn": turn_no,
                "model": ev_model,
                "is_session_summary": is_session_summary,
                "ev_is_cumulative": ev_is_cumulative,
                "ev_type": ev_type,
                "total_input": None,
                "cache_read": None,
                "cache_write": None,
                "output_tokens": None,
                "input_includes_cache": None,
                "raw_cost": raw_cost,
                "currency": currency,
                "unknown_reason": "contradictory_usage_schema",
                "missing_usage_dict": False,
            }
            if raw_call_id and not is_session_summary:
                call_id_to_turn[raw_call_id] = turn_no
            if not is_session_summary:
                has_per_call = True
            continue

        total_input: int | None = None
        cache_read: int | None = None
        cache_write: int | None = None
        output_tokens = _strict_nonneg_int(
            usage.get("output_tokens")
            if "output_tokens" in usage
            else (
                usage.get("completion_tokens")
                if "completion_tokens" in usage
                else (usage.get("outputTokens") if "outputTokens" in usage else usage.get("output"))
            )
        )
        input_includes_cache: bool | None = None
        unknown_reason = ""

        if is_opencode_step:
            raw_in = _strict_nonneg_int(usage.get("input"))
            raw_out = _strict_nonneg_int(usage.get("output"))
            has_total = "total" in usage
            raw_tot = _strict_nonneg_int(usage.get("total")) if has_total else None
            has_reas = "reasoning" in usage
            raw_reas = _strict_nonneg_int(usage.get("reasoning")) if has_reas else 0
            has_cache_key = "cache" in usage
            cache_obj = usage.get("cache") if isinstance(usage.get("cache"), dict) else None
            malformed_cache = has_cache_key and usage.get("cache") is not None and cache_obj is None
            has_cr = bool(cache_obj is not None and "read" in cache_obj)
            has_cw = bool(cache_obj is not None and "write" in cache_obj)
            c_read = _strict_nonneg_int(cache_obj.get("read")) if has_cr else None
            c_write = _strict_nonneg_int(cache_obj.get("write")) if has_cw else None
            if raw_in is None:
                unknown_reason = "missing_input_tokens"
            elif (
                malformed_cache
                or (has_reas and raw_reas is None)
                or (has_cr and c_read is None)
                or (has_cw and c_write is None)
                or (has_total and raw_tot is None)
                or ("output" in usage and raw_out is None)
            ):
                unknown_reason = "invalid_cached_token_field"
            elif c_read is None:
                total_input = raw_in
                input_includes_cache = True
                unknown_reason = "cache_read_not_reported"
            elif raw_out is None:
                unknown_reason = "ambiguous_cache_accounting"
            else:
                cw = c_write or 0
                rs = raw_reas or 0
                # OpenCode docs: `input` is uncached input, `cache.read` is cached input,
                # `cache.write` is cache write. `total` is optional/advisory: it may be
                # missing/0, include or exclude cache.write/reasoning across versions.
                excl_totals = {
                    raw_in + c_read + cw + raw_out + rs,
                    raw_in + c_read + cw + raw_out,
                    raw_in + c_read + raw_out + rs,
                    raw_in + c_read + raw_out,
                }
                incl_totals = {
                    raw_in + raw_out + rs,
                    raw_in + raw_out,
                }
                if not has_total or raw_tot == 0:
                    if c_read == 0 and cw == 0:
                        total_input = raw_in
                        cache_read = 0
                        cache_write = c_write
                        input_includes_cache = False
                    else:
                        unknown_reason = "ambiguous_cache_accounting"
                else:
                    matches_excl = raw_tot in excl_totals
                    matches_incl = raw_tot in incl_totals
                    if matches_excl and not matches_incl:
                        total_input = raw_in + c_read + cw
                        cache_read = c_read
                        cache_write = c_write
                        input_includes_cache = False
                    elif matches_incl and not matches_excl:
                        if c_read + cw > raw_in:
                            unknown_reason = "invalid_usage_bounds"
                        else:
                            total_input = raw_in
                            cache_read = c_read
                            cache_write = c_write
                            input_includes_cache = True
                    elif matches_excl and matches_incl and c_read + cw == 0:
                        total_input = raw_in
                        cache_read = c_read
                        cache_write = c_write
                        input_includes_cache = False
                    else:
                        unknown_reason = "ambiguous_cache_accounting"
        elif has_camel_usage:
            raw_in = _strict_nonneg_int(usage.get("inputTokens"))
            raw_out = _strict_nonneg_int(usage.get("outputTokens"))
            raw_tot = _strict_nonneg_int(usage.get("totalTokens"))
            has_cr = "cacheReadTokens" in usage
            has_cw = "cacheWriteTokens" in usage
            c_read = _strict_nonneg_int(usage.get("cacheReadTokens")) if has_cr else None
            c_write = _strict_nonneg_int(usage.get("cacheWriteTokens")) if has_cw else None
            rs_candidates: list[int | None] = []
            if "reasoningTokens" in usage:
                rs_candidates.append(_strict_nonneg_int(usage.get("reasoningTokens")))
            if "thinkingTokens" in usage:
                rs_candidates.append(_strict_nonneg_int(usage.get("thinkingTokens")))
            has_rs = bool(rs_candidates)
            rs_invalid = any(v is None for v in rs_candidates) or (
                len({v for v in rs_candidates if v is not None}) > 1
            )
            rs_val = rs_candidates[0] if (has_rs and not rs_invalid) else 0
            if raw_in is None:
                unknown_reason = "missing_input_tokens"
            elif (
                (has_cr and c_read is None)
                or (has_cw and c_write is None)
                or (has_rs and rs_invalid)
                or ("outputTokens" in usage and raw_out is None)
                or ("totalTokens" in usage and raw_tot is None)
            ):
                unknown_reason = "invalid_cached_token_field"
            elif c_read is None:
                total_input = raw_in
                input_includes_cache = True
                unknown_reason = "cache_read_not_reported"
            elif raw_tot is None or raw_out is None:
                unknown_reason = "ambiguous_cache_accounting"
            else:
                cw = c_write or 0
                rs = rs_val or 0
                excl_set = {raw_in + c_read + cw + raw_out, raw_in + c_read + cw + raw_out + rs}
                incl_set = {raw_in + raw_out, raw_in + raw_out + rs}
                if c_read == 0 and cw == 0 and raw_tot in incl_set:
                    total_input = raw_in
                    cache_read = 0
                    cache_write = c_write
                    input_includes_cache = False
                elif raw_tot in excl_set and raw_tot not in incl_set:
                    total_input = raw_in + c_read + cw
                    cache_read = c_read
                    cache_write = c_write
                    input_includes_cache = False
                elif raw_tot in incl_set and raw_tot not in excl_set:
                    if c_read + cw > raw_in:
                        unknown_reason = "invalid_usage_bounds"
                    else:
                        total_input = raw_in
                        cache_read = c_read
                        cache_write = c_write
                        input_includes_cache = True
                else:
                    unknown_reason = "ambiguous_cache_accounting"
        elif has_anthropic_cache:
            base_in = _strict_nonneg_int(usage.get("input_tokens"))
            c_read = _strict_nonneg_int(usage.get("cache_read_input_tokens"))
            # Explicit null or invalid cache_creation_input_tokens MUST NOT be coerced to 0!
            has_c_write_key = "cache_creation_input_tokens" in usage
            c_write = _strict_nonneg_int(usage.get("cache_creation_input_tokens"))
            if base_in is None or c_read is None:
                unknown_reason = "missing_anthropic_input_or_cache_read"
            elif has_c_write_key and c_write is None:
                unknown_reason = "invalid_or_null_anthropic_cache_creation"
            else:
                # Anthropic docs: total input = uncached input_tokens + cache_read + cache_creation
                total_input = base_in + c_read + (c_write or 0)
                cache_read = c_read
                cache_write = c_write
                input_includes_cache = False
        else:
            in_candidates: list[int | None] = []
            if "input_tokens" in usage:
                in_candidates.append(_strict_nonneg_int(usage.get("input_tokens")))
            if "prompt_tokens" in usage:
                in_candidates.append(_strict_nonneg_int(usage.get("prompt_tokens")))
            raw_in: int | None = None
            if in_candidates:
                if any(v is None for v in in_candidates):
                    unknown_reason = "missing_input_tokens"
                elif len(set(in_candidates)) > 1:
                    unknown_reason = "contradictory_input_token_fields"
                else:
                    raw_in = in_candidates[0]

            # Check ALL present OpenAI cached-token aliases independently (never silently ignore conflicting details!)
            cached_candidates: list[int | None] = []
            if "cached_input_tokens" in usage:
                cached_candidates.append(_strict_nonneg_int(usage.get("cached_input_tokens")))
            if "cached_tokens" in usage:
                cached_candidates.append(_strict_nonneg_int(usage.get("cached_tokens")))
            if "cache_read_tokens" in usage:
                cached_candidates.append(_strict_nonneg_int(usage.get("cache_read_tokens")))
            if isinstance(in_details, dict) and "cached_tokens" in in_details:
                cached_candidates.append(_strict_nonneg_int(in_details.get("cached_tokens")))
            if isinstance(pr_details, dict) and "cached_tokens" in pr_details:
                cached_candidates.append(_strict_nonneg_int(pr_details.get("cached_tokens")))

            raw_cached: int | None = None
            if not unknown_reason and cached_candidates:
                if any(v is None for v in cached_candidates):
                    unknown_reason = "invalid_cached_token_field"
                elif len(set(cached_candidates)) > 1:
                    unknown_reason = "contradictory_cached_token_fields"
                else:
                    raw_cached = cached_candidates[0]

            if unknown_reason:
                if raw_in is not None and unknown_reason in ("contradictory_cached_token_fields", "invalid_cached_token_field"):
                    total_input = raw_in
            elif raw_in is None:
                unknown_reason = "missing_input_tokens"
            elif raw_cached is None:
                total_input = raw_in
                cache_read = None
                input_includes_cache = True
                unknown_reason = "cache_read_not_reported"
            else:
                has_tot_snake = "total_tokens" in usage
                has_think_snake = "thinking_tokens" in usage
                has_out_snake = "output_tokens" in usage
                raw_tot_snake = _strict_nonneg_int(usage.get("total_tokens")) if has_tot_snake else None
                raw_think_snake = _strict_nonneg_int(usage.get("thinking_tokens")) if has_think_snake else 0
                if "cache_read_tokens" in usage:
                    if (
                        (has_think_snake and raw_think_snake is None)
                        or (has_tot_snake and raw_tot_snake is None)
                        or (has_out_snake and output_tokens is None)
                    ):
                        unknown_reason = "invalid_cached_token_field"
                    elif raw_tot_snake is None or output_tokens is None:
                        unknown_reason = "ambiguous_cache_accounting"
                    else:
                        ts = raw_think_snake or 0
                        excl_s = {raw_in + raw_cached + output_tokens, raw_in + raw_cached + output_tokens + ts}
                        incl_s = {raw_in + output_tokens, raw_in + output_tokens + ts}
                        if raw_cached == 0 and raw_tot_snake in incl_s:
                            total_input = raw_in
                            cache_read = 0
                            input_includes_cache = True
                        elif raw_tot_snake in excl_s and raw_tot_snake not in incl_s:
                            total_input = raw_in + raw_cached
                            cache_read = raw_cached
                            input_includes_cache = False
                        elif raw_tot_snake in incl_s and raw_tot_snake not in excl_s:
                            if raw_cached > raw_in:
                                unknown_reason = "invalid_usage_bounds"
                            else:
                                total_input = raw_in
                                cache_read = raw_cached
                                input_includes_cache = True
                        else:
                            unknown_reason = "ambiguous_cache_accounting"
                elif raw_cached > raw_in:
                    unknown_reason = "invalid_usage_bounds"
                else:
                    total_input = raw_in
                    cache_read = raw_cached
                    input_includes_cache = True

        if (
            _is_error_usage_event(ev, ev_type)
            and _is_all_zero_usage_event(total_input, cache_read, cache_write, output_tokens, raw_cost)
        ):
            # 401 / failed CLI calls frequently emit all-zero usage; never record them as exact 0-token calls.
            turn_seq = turn_seq_before
            open_anthropic_msg_has_usage = open_anthropic_before
            continue

        if raw_call_id and not is_session_summary:
            call_id_to_turn[raw_call_id] = turn_no

        # Streaming final frame vs final receipt with same (call_id, turn): overwrite in-place before delta pass.
        raw_by_key[(call_id, turn_no)] = {
            "call_id": call_id,
            "turn": turn_no,
            "model": ev_model,
            "is_session_summary": is_session_summary,
            "ev_is_cumulative": ev_is_cumulative,
            "ev_type": ev_type,
            "total_input": total_input,
            "cache_read": cache_read,
            "cache_write": cache_write,
            "output_tokens": output_tokens,
            "input_includes_cache": input_includes_cache,
            "raw_cost": raw_cost,
            "currency": currency,
            "unknown_reason": unknown_reason,
            "missing_usage_dict": False,
        }
        if not is_session_summary:
            has_per_call = True

    # Pass 2: compute independent per-metric running totals & cumulative deltas on deduplicated call sequence.
    # Uses Decimal for cost accumulation/deltas so micro-costs (e.g. $0.0000124) never accumulate rounding drift!
    from decimal import Decimal, InvalidOperation

    def _to_dec(val: float | None) -> Decimal | None:
        if val is None:
            return None
        try:
            return Decimal(str(val))
        except (InvalidOperation, ValueError):
            return None

    seen_any_call = False
    acc_in: int | None = None
    in_broken = False
    acc_cr: int | None = None
    cr_broken = False
    acc_cw: int | None = None
    cw_broken = False
    acc_out: int | None = None
    out_broken = False
    acc_cost: Decimal | None = None
    acc_cur = ""
    cost_broken = False

    for key, item in raw_by_key.items():
        is_session_summary = bool(item["is_session_summary"])
        ev_is_cumulative = bool(item["ev_is_cumulative"])
        total_input = item["total_input"]
        cache_read = item["cache_read"]
        cache_write = item["cache_write"]
        output_tokens = item["output_tokens"]
        raw_cost = item["raw_cost"]
        currency = str(item["currency"] or "")
        unknown_reason = str(item["unknown_reason"] or "")

        if not is_session_summary:
            if item.get("missing_usage_dict"):
                if seen_any_call:
                    in_broken = True
                    cr_broken = True
                    cw_broken = True
                    out_broken = True
                    cost_broken = True
                else:
                    seen_any_call = True
                    in_broken = True
                    cr_broken = True
                    cw_broken = True
                    out_broken = True
                    cost_broken = True
            elif not ev_is_cumulative:
                # Incremental call: advance running totals for any future cumulative receipt in the same scope!
                seen_any_call = True
                if total_input is not None and not in_broken:
                    acc_in = (acc_in or 0) + total_input
                else:
                    in_broken = True
                if cache_read is not None and not cr_broken:
                    acc_cr = (acc_cr or 0) + cache_read
                else:
                    cr_broken = True
                if cache_write is not None and not cw_broken:
                    acc_cw = (acc_cw or 0) + cache_write
                elif acc_cw is not None:
                    cw_broken = True
                if output_tokens is not None and not out_broken:
                    acc_out = (acc_out or 0) + output_tokens
                elif acc_out is not None:
                    out_broken = True
                if raw_cost is not None and currency:
                    dec_raw = _to_dec(raw_cost)
                    if dec_raw is not None and not cost_broken:
                        if acc_cost is None:
                            acc_cost = dec_raw
                            acc_cur = currency
                        elif currency == acc_cur:
                            acc_cost = acc_cost + dec_raw
                        else:
                            cost_broken = True
                    elif dec_raw is None:
                        cost_broken = True
                else:
                    cost_broken = True
            else:
                # Cumulative call: subtract running accounted totals (from all prior cumulative + incremental calls)
                if not seen_any_call:
                    seen_any_call = True
                    if total_input is not None:
                        acc_in = total_input
                    else:
                        in_broken = True
                    if cache_read is not None:
                        acc_cr = cache_read
                    else:
                        cr_broken = True
                    if cache_write is not None:
                        acc_cw = cache_write
                    if output_tokens is not None:
                        acc_out = output_tokens
                    if raw_cost is not None and currency:
                        dec_raw0 = _to_dec(raw_cost)
                        if dec_raw0 is not None:
                            acc_cost = dec_raw0
                            acc_cur = currency
                        else:
                            cost_broken = True
                    else:
                        cost_broken = True
                else:
                    # Independent input delta
                    if total_input is None:
                        in_broken = True
                    elif in_broken:
                        acc_in = total_input
                        in_broken = False
                        total_input = None
                        unknown_reason = unknown_reason or "cumulative_input_gap"
                    elif acc_in is not None:
                        d_in = total_input - acc_in
                        if d_in >= 0:
                            acc_in = total_input
                            total_input = d_in
                        else:
                            total_input = None
                            in_broken = True
                            unknown_reason = unknown_reason or "ambiguous_cumulative_scope"

                    # Independent cache_read delta (missing mid-stream breaks cache_read baseline without corrupting cost!)
                    if cache_read is None:
                        cr_broken = True
                    elif cr_broken:
                        acc_cr = cache_read
                        cr_broken = False
                        cache_read = None
                        unknown_reason = unknown_reason or "cumulative_cache_read_gap"
                    elif acc_cr is not None:
                        d_cr = cache_read - acc_cr
                        if d_cr >= 0 and (total_input is None or d_cr <= total_input):
                            acc_cr = cache_read
                            cache_read = d_cr
                        else:
                            cache_read = None
                            cr_broken = True
                            unknown_reason = unknown_reason or "ambiguous_cumulative_scope"

                    # Independent cache_write delta
                    if cache_write is None:
                        if acc_cw is not None:
                            cw_broken = True
                    elif cw_broken:
                        acc_cw = cache_write
                        cw_broken = False
                        cache_write = None
                    elif acc_cw is not None:
                        d_cw = cache_write - acc_cw
                        if d_cw >= 0:
                            acc_cw = cache_write
                            cache_write = d_cw
                        else:
                            cache_write = None
                            cw_broken = True
                            unknown_reason = unknown_reason or "ambiguous_cumulative_scope"
                    else:
                        acc_cw = cache_write

                    # Independent output delta
                    if output_tokens is None:
                        if acc_out is not None:
                            out_broken = True
                    elif out_broken:
                        acc_out = output_tokens
                        out_broken = False
                        output_tokens = None
                    elif acc_out is not None:
                        d_out = output_tokens - acc_out
                        if d_out >= 0:
                            acc_out = output_tokens
                            output_tokens = d_out
                        else:
                            output_tokens = None
                            out_broken = True
                            unknown_reason = unknown_reason or "ambiguous_cumulative_scope"
                    else:
                        acc_out = output_tokens

                    # Independent cost delta using exact Decimal arithmetic (no intermediate 6-decimal drift!)
                    dec_cum_cost = _to_dec(raw_cost) if (raw_cost is not None and currency) else None
                    if dec_cum_cost is None:
                        raw_cost = None
                        currency = ""
                        cost_broken = True
                    elif cost_broken:
                        acc_cost = dec_cum_cost
                        acc_cur = currency
                        cost_broken = False
                        raw_cost = None
                        currency = ""
                    elif acc_cost is not None:
                        if currency != acc_cur:
                            raw_cost = None
                            currency = ""
                            cost_broken = True
                            unknown_reason = unknown_reason or "ambiguous_cumulative_scope"
                        else:
                            d_cost_dec = dec_cum_cost - acc_cost
                            if d_cost_dec < Decimal("-1e-12"):
                                raw_cost = None
                                currency = ""
                                cost_broken = True
                                unknown_reason = unknown_reason or "ambiguous_cumulative_scope"
                            else:
                                acc_cost = dec_cum_cost
                                raw_cost = 0.0 if d_cost_dec < Decimal("0") else float(d_cost_dec)

                    # If tokens went backwards/impossible overall (ambiguous_cumulative_scope), fail closed on cache/input too
                    if unknown_reason == "ambiguous_cumulative_scope":
                        total_input = None
                        cache_read = None
                        if cost_broken:
                            raw_cost = None
                            currency = ""

        precision = "exact" if (total_input is not None and cache_read is not None and not unknown_reason) else "unknown"
        keep_input = (
            not unknown_reason
            or unknown_reason in (
                "cache_read_not_reported",
                "cumulative_cache_read_gap",
                "contradictory_cached_token_fields",
                "invalid_cached_token_field",
            )
        )
        by_key[key] = UsageRecord(
            call_id=str(item["call_id"]),
            turn=int(item["turn"]),
            role=role,
            model=str(item["model"]),
            purpose=purpose,
            input_tokens=total_input if keep_input else None,
            cache_read_tokens=cache_read if not unknown_reason else None,
            cache_write_tokens=cache_write if not unknown_reason else None,
            output_tokens=output_tokens,
            input_includes_cache=item["input_includes_cache"],
            is_cumulative=bool(is_session_summary or item["ev_type"] == "result"),
            granularity="session_summary" if is_session_summary else "call",
            source="cli_jsonl",
            precision=precision,
            cost_amount=raw_cost,
            cost_currency=currency,
            unknown_reason=_sanitize_usage_meta(unknown_reason, 80),
        )

    if by_key:
        records = list(by_key.values())
        # Attach forward_bytes once AFTER deduplication so streaming overwrites never erase it.
        if forward_bytes is not None:
            target = next((r for r in records if r.granularity != "session_summary"), records[0])
            target.forward_bytes = forward_bytes
        return records
    return [
        UsageRecord(
            call_id="call-1",
            turn=1,
            role=role,
            model=_sanitize_usage_meta(model, 80),
            purpose=purpose,
            granularity="call",
            source="unknown",
            precision="unknown",
            forward_bytes=forward_bytes,
            unknown_reason="usage_not_reported_by_cli",
        )
    ]


@dataclass(frozen=True)
class AdapterCapabilities:
    lead: bool = False
    worker: bool = True
    readonly_advisor: bool = False
    streaming_discuss: bool = False
    resume_session: bool = True
    model_override: bool = True
    effort_override: bool = True
    output_limit_bytes: int = 8 * 1024 * 1024
    stall_timeout_sec: int = 480
    use_default_desktop: bool = False
    ignore_stderr_activity: bool = True
    stateful_stream: bool = False
    priority_rank: int = 50

    def to_dict(self) -> dict[str, Any]:
        return {
            "lead": self.lead,
            "worker": self.worker,
            "readonlyAdvisor": self.readonly_advisor,
            "streamingDiscuss": self.streaming_discuss,
            "resumeSession": self.resume_session,
            "modelOverride": self.model_override,
            "effortOverride": self.effort_override,
        }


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


def extract_safe_cmd_program(cmd_text: str) -> str:
    """Return a known benign tool name ONLY when cleanly parsed from the command head."""
    raw = str(cmd_text or "").strip()
    if not raw or any(ch in raw for ch in ("\n", "\r")):
        return ""
    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError:
        return ""
    if not tokens:
        return ""
    first = tokens[0].strip()
    if not first or "=" in first or first.startswith("-"):
        return ""
    base = first.replace("\\", "/").rsplit("/", 1)[-1]
    base_no_ext = re.sub(r"(?i)\.(?:exe|cmd|bat|ps1)$", "", base).casefold()
    if base_no_ext in _KNOWN_SAFE_CMD_PROGS:
        return base_no_ext
    return ""


def compact_activity_text(raw: str, workspace: Path | None = None, max_chars: int = 88) -> str:
    txt = str(raw or "")
    txt = _AUTH_HEADER_RE.sub(r"\1[SECRET_REDACTED]", txt)
    txt = _HYPHEN_SECRET_HEADER_RE.sub(r"\1[SECRET_REDACTED]", txt)
    txt = _CLI_SECRET_FLAG_RE.sub(r"\1[SECRET_REDACTED]", txt)
    txt = redact_secrets_only(txt)
    if workspace is not None:
        ws_str = str(workspace).replace("\\", "/").rstrip("/")
        txt_norm = txt.replace("\\", "/")
        if ws_str:
            ws_re = re.compile(re.escape(ws_str) + r"(?:/+|(?=$|[\s'\"`,;)\]}]))", re.IGNORECASE)
            txt = ws_re.sub("", txt_norm)
    txt = re.sub(r"[\r\n\t\x00-\x1f]+", " ", txt).strip()
    txt = re.sub(r"\s{2,}", " ", txt)
    if len(txt) <= max_chars:
        return txt
    return txt[: max(0, max_chars - 3)].rstrip() + "..."


def classify_tool_activity(tool_name: str, args_obj: Any, workspace: Path | None = None) -> tuple[str, str]:
    name = str(tool_name or "").strip()
    target = ""
    if isinstance(args_obj, str):
        raw_s = args_obj.strip()
        if raw_s.startswith("{"):
            try:
                parsed = json.loads(raw_s)
                args_obj = parsed if isinstance(parsed, dict) else None
            except ValueError:
                args_obj = None
    if isinstance(args_obj, dict):
        for key in (
            "file_path", "filePath", "path", "Path", "target_file", "TargetFile",
            "command", "CommandLine", "cmd", "query", "pattern", "SearchPath",
        ):
            val = args_obj.get(key)
            if isinstance(val, str) and val.strip():
                target = val.strip()
                break
    elif isinstance(args_obj, str) and args_obj.strip():
        target = args_obj.strip()

    if _CMD_TOOL_RE.search(name):
        prog = extract_safe_cmd_program(target)
        if _TEST_CMD_RE.search(target):
            return "testing", f"验测 ({prog})" if prog else "运行验收测试"
        return "running_cmd", f"执行命令 ({prog})" if prog else f"执行命令 ({name[:20]})"
    short_target = compact_activity_text(target, workspace, max_chars=64) if target else ""
    if _EDIT_TOOL_RE.search(name):
        return "editing", compact_activity_text(f"修改 {short_target}" if short_target else f"修改代码 ({name[:20]})", workspace)
    if _READ_TOOL_RE.search(name):
        return "reading", compact_activity_text(f"读取 {short_target}" if short_target else f"检索代码 ({name[:20]})", workspace)
    return "running_cmd", compact_activity_text(f"调用工具 {name[:24]}" if name else "调用工具", workspace)


def build_base_child_env() -> dict[str, str]:
    env = dict(os.environ)
    for drop in _DROP_ENV_KEYS:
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
    return strip_parent_agent_session_env(
        env,
        extra_strip=("TEAMUP_CLI_TOKEN",),
    )


def _sanitized_search_path() -> str:
    raw = os.environ.get("PATH") or ""
    parts: list[str] = []
    for seg in raw.split(os.pathsep):
        s = seg.strip()
        if not s or s in (".", "./", ".\\"):
            continue
        if s.startswith("\\\\") or s.startswith("//"):
            continue
        parts.append(s)
    return os.pathsep.join(parts)


def safe_exe_basename(exe_hint: str) -> str:
    txt = str(exe_hint or "").strip()
    if not txt:
        return "<configured>"
    return Path(txt).name or "<configured>"


def _is_unc_path(raw: str) -> bool:
    return raw.startswith("\\\\") or raw.startswith("//")


def _is_safe_regular_file(p: Path) -> bool:
    try:
        if not p.is_absolute() or _is_unc_path(str(p)):
            return False
        if p.is_symlink():
            return False
        return p.is_file()
    except OSError:
        return False


def resolve_executable(exe_hint: str, *, fallback_names: tuple[str, ...] = ()) -> str:
    """Resolve an explicit absolute executable path or PATH binary name safely (no CWD/UNC hijack)."""
    hint = str(exe_hint or "").strip()
    clean_path = _sanitized_search_path()
    if hint:
        if _is_unc_path(hint) or "\x00" in hint:
            return ""
        has_sep = ("/" in hint) or ("\\" in hint) or (os.name == "nt" and len(hint) >= 2 and hint[1] == ":")
        if has_sep:
            expanded = Path(os.path.expandvars(hint)).expanduser()
            if _is_safe_regular_file(expanded):
                return str(expanded)
            return ""
        found = shutil.which(hint, path=clean_path) if clean_path else None
        if found:
            fp = Path(found)
            if fp.is_absolute() and not _is_unc_path(found) and fp.is_file():
                return str(fp)
        return ""
    for name in fallback_names:
        if not name or _is_unc_path(name) or "/" in name or "\\" in name:
            continue
        found = shutil.which(name, path=clean_path) if clean_path else None
        if found:
            fp = Path(found)
            if fp.is_absolute() and not _is_unc_path(found) and fp.is_file():
                return str(fp)
    return ""


def resolve_npm_cmd_node_entry(
    cmd_path: str,
    rel_js_candidates: tuple[str, ...],
) -> tuple[str, str]:
    """On Windows, unwrap an npm `.cmd`/`.bat` shim directly to `(node_exe, entry_js)` for CreateProcessW."""
    p = Path(cmd_path)
    if p.suffix.lower() not in (".cmd", ".bat"):
        return cmd_path, ""
    if os.name != "nt":
        return cmd_path, ""
    parent = p.parent
    entry_js = ""
    for rel in rel_js_candidates:
        cand = parent / rel
        if _is_safe_regular_file(cand):
            entry_js = str(cand)
            break
    if not entry_js:
        return "", ""
    sibling_node = parent / "node.exe"
    node_exe = str(sibling_node) if _is_safe_regular_file(sibling_node) else resolve_executable("node.exe")
    if not node_exe:
        return "", ""
    return node_exe, entry_js


_RESERVED_TRUST_EXTRA_KEYS = frozenset((
    "sha256",
    "pinned_sha256",
    "pin_sha256",
    "pin",
    "publisher",
    "verified",
    "trust_mode",
    "attested",
))


def sanitize_user_extra(extra: dict[str, Any] | None) -> dict[str, str]:
    """Strip reserved trust/pin metadata keys from user-supplied `hosts.json` extra dicts."""
    if not isinstance(extra, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in extra.items():
        ks = str(k or "").strip()
        if not ks or ks.lower() in _RESERVED_TRUST_EXTRA_KEYS:
            continue
        out[ks] = str(v)
    return out


class CliAdapter:
    """Abstract base class for every built-in or user-declared Team Up CLI adapter."""

    role: str = ""
    label: str = ""
    badge: str = "?"
    builtin: bool = True
    enabled: bool = True
    capabilities: AdapterCapabilities = AdapterCapabilities()
    default_model: str = ""
    default_effort: str = ""
    supported_models: tuple[str, ...] = ()
    supported_efforts: tuple[str, ...] = ()

    def __init__(
        self,
        *,
        exe_override: str = "",
        label_override: str = "",
        badge_override: str = "",
        enabled: bool = True,
        priority_override: int | None = None,
        default_model: str = "",
        default_effort: str = "",
        supported_models: tuple[str, ...] | None = None,
        supported_efforts: tuple[str, ...] | None = None,
        extra_override: dict[str, str] | None = None,
        lead_override: bool | None = None,
    ) -> None:
        self.exe_override = str(exe_override or "").strip()
        if label_override:
            self.label = str(label_override).strip()[:40]
        if badge_override:
            self.badge = str(badge_override).strip()[:2].upper()
        self.enabled = bool(enabled)
        self.extra_override = sanitize_user_extra(extra_override)
        if default_model:
            self.default_model = str(default_model).strip()
        if default_effort:
            self.default_effort = str(default_effort).strip()
        if supported_models is not None:
            self.supported_models = tuple(
                str(m).strip() for m in supported_models if isinstance(m, str) and m.strip()
            )
        if supported_efforts is not None:
            self.supported_efforts = tuple(
                str(e).strip() for e in supported_efforts if isinstance(e, str) and e.strip()
            )
        caps = self.capabilities
        if priority_override is not None or lead_override is not None:
            caps = AdapterCapabilities(
                # Security invariant: hosts.json can only disable lead, NEVER elevate non-lead adapters
                lead=(caps.lead and bool(lead_override)) if lead_override is not None else caps.lead,
                worker=caps.worker,
                # Security invariant: hosts.json can NEVER elevate readonly_advisor!
                readonly_advisor=caps.readonly_advisor,
                streaming_discuss=caps.streaming_discuss,
                resume_session=caps.resume_session,
                model_override=caps.model_override,
                effort_override=caps.effort_override,
                output_limit_bytes=caps.output_limit_bytes,
                stall_timeout_sec=caps.stall_timeout_sec,
                use_default_desktop=caps.use_default_desktop,
                ignore_stderr_activity=caps.ignore_stderr_activity,
                stateful_stream=caps.stateful_stream,
                priority_rank=int(priority_override) if priority_override is not None else caps.priority_rank,
            )
            self.capabilities = caps

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        """Return `(exe_path, extra_dict, missing_reason)`."""
        return "", {}, f"未检测到 {self.role} CLI"

    def discover(self) -> HostCliInfo:
        if not self.enabled:
            return HostCliInfo(
                role=self.role,
                configured=False,
                exe="",
                status="disabled",
                reason="已在配置中禁用",
            )
        exe, extra, missing_reason = self.discover_exe()
        safe_extra = dict(extra)
        if self.exe_override:
            for rk in _RESERVED_TRUST_EXTRA_KEYS:
                safe_extra.pop(rk, None)
        merged_extra = {**safe_extra, **sanitize_user_extra(self.extra_override)}
        if not exe:
            return HostCliInfo(
                role=self.role,
                configured=False,
                exe="",
                status="missing",
                reason=missing_reason or f"未检测到 {self.label or self.role} CLI",
                extra=merged_extra,
            )
        info = HostCliInfo(
            role=self.role,
            configured=True,
            exe=exe,
            status="ready",
            reason="",
            extra=merged_extra,
        )
        version_argv = self.build_version_argv(info)
        if version_argv:
            try:
                info.version = detect_cli_version(
                    version_argv,
                    env=self.build_env(dict(os.environ), cli_info=info),
                )
            except Exception:
                info.version = ""
        return info

    def build_version_argv(self, cli: HostCliInfo) -> list[str]:
        """Return argv that probes the CLI version without launching a desktop GUI shell."""
        if self.builtin and cli.exe:
            return [cli.exe, "--version"]
        return []

    def build_env(
        self,
        base_env: dict[str, str],
        *,
        effort: str | None = None,
        cli_info: HostCliInfo | None = None,
    ) -> dict[str, str]:
        return strip_parent_agent_session_env(
            dict(base_env),
            extra_strip=("TEAMUP_CLI_TOKEN",),
        )

    def needs_clean_launch_cwd(self, workspace: Path, *, read_only: bool = False) -> bool:
        """Return True when launching in `workspace` risks loading repo-local bootstrap config (e.g. `.env`)."""
        return False

    def build_argv(
        self,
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
        raise NotImplementedError(f"{self.__class__.__name__}.build_argv not implemented")

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        return False

    def new_stream_state(self) -> Any:
        return None

    def advance_stream_state(
        self,
        state: Any,
        event: dict[str, Any],
        *,
        provisional: bool = False,
    ) -> tuple[bool, bool, bool]:
        """Advance per-adapter stream state for early-stop & waiting-bg detection.

        Returns `(is_terminal, revoke_early_done, waiting_bg)`:
        - `is_terminal`: True when this event confirms clean completion for early-stop arming.
        - `revoke_early_done`: True when new activity/error revokes any previously armed early-stop.
        - `waiting_bg`: True while the agent explicitly reported waiting on background work.
        """
        return self.is_terminal_event(event), False, False

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        """Return `(completed_event_seen, session_id, actual_model, summary)`."""
        return False, "", "", ""

    def extract_usage_records(
        self,
        raw_stdout: bytes,
        *,
        model: str = "",
        purpose: str = "implement",
        forward_bytes: int | None = None,
    ) -> list[UsageRecord]:
        """Extract optional per-call usage records alongside `parse_output` (unknown when unreported)."""
        events = parse_jsonl_events(raw_stdout)
        return extract_usage_from_jsonl_events(
            events,
            role=self.role,
            model=model,
            purpose=purpose,
            forward_bytes=forward_bytes,
        )

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        return None

    def health_check(self, cli: HostCliInfo) -> dict[str, Any]:
        ok = bool(cli.configured and cli.exe and cli.status == "ready")
        return {
            "role": self.role,
            "ok": ok,
            "configured": bool(cli.configured),
            "status": cli.status,
            "reason": cli.reason,
            "exeBasename": Path(cli.exe).name if cli.exe else "",
        }

    def to_metadata(self, cli: HostCliInfo | None = None) -> dict[str, Any]:
        info = cli or self.discover()
        return {
            "id": self.role,
            "label": self.label or self.role,
            "badge": self.badge or self.role[:1].upper(),
            "builtin": self.builtin,
            "enabled": self.enabled,
            "configured": bool(info.configured),
            "status": info.status,
            "reason": info.reason,
            "version": info.version,
            "exeBasename": Path(info.exe).name if info.exe else "",
            "capabilities": self.capabilities.to_dict(),
            "defaultModel": self.default_model,
            "defaultEffort": self.default_effort,
            "supportedModels": list(self.supported_models),
            "supportedEfforts": list(self.supported_efforts),
            "priorityRank": self.capabilities.priority_rank,
        }
