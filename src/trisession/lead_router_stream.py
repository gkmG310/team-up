"""Streaming redaction, prompt assembly, discussion state, and JSON parsing for lead_router."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
import hashlib
import json
import re
from typing import Any
import unicodedata

from .readable_diff import (
    _PEM_BEGIN_RE as _SHARED_PEM_BEGIN_RE,
    _PEM_END_RE as _SHARED_PEM_END_RE,
    _REDACTED as _SHARED_REDACTED,
    redact_secrets_only,
)

MAX_DISCUSS_THINKING_CHARS = 4000
MAX_DISCUSS_TURN_CHARS = 2400
SESSION_REUSE_CONTEXT_CAP = 0.70

DEFAULT_BAKEOFF_POOL: tuple[str, ...] = (
    "dsh",
    "kimicode",
    "opencode",
    "kimiwork",
    "antigravity",
    "zcode",
)

LEAD_DISCUSS_STATIC_PREFIX = (
    "You are TeamUp's Lead coordinator helping the user analyze, troubleshoot, and design "
    "BEFORE dispatching workers. Operate strictly READ-ONLY: do NOT write code, edit files, "
    "or execute repo mutations.\n"
    "Rules:\n"
    "1. Always answer the user's LATEST message directly and naturally in concise Chinese (<=2200 chars). "
    "If the user switches topic, asks a meta/diagnostic question, or asks for an explanation, answer THAT "
    "question directly and set readyToDispatch=false instead of forcing a dispatch plan.\n"
    "2. When continuing the active engineering plan, preserve prior settled constraints and the chosen option "
    "definition in 'conclusion' and 'constraints'.\n"
    "3. Prefer assigning \"codex\" as primary executor for high-difficulty backend architecture, concurrency, "
    "security, and core-engine tasks when Codex quota is healthy.\n"
    "4. Output in this exact 3-part format (no outer markdown fence):\n"
    "<thinking>\n"
    "2-4 concise Chinese bullet points showing your reasoning (user intent, key trade-offs, whether ready to dispatch).\n"
    "</thinking>\n"
    "<concise natural Chinese reply directly answering the user>\n"
    "<teamup_meta>{\"title\":\"<short title <=40 chars>\","
    "\"conclusion\":\"<concrete chosen option & scope when ready, else empty string>\","
    "\"constraints\":[\"<hard constraints to preserve in formal draft>\"],"
    "\"suggestedRoles\":[\"dsh\",\"kimicode\"],"
    "\"bakeoffSuggested\":false,"
    "\"readyToDispatch\":false}</teamup_meta>"
)

LEAD_BAKEOFF_STATIC_PREFIX = (
    "You are TeamUp's Lead coordinator doing a strictly READ-ONLY comparison of sealed worker "
    "bake-off proposals.\n"
    "Rules:\n"
    "1. Evaluate strictly from the sealed proposal evidence below; do NOT invent filenames or unverified claims.\n"
    "2. Recommend a winner ONLY when >=2 roles have returned readable proposal content; otherwise set recommendedRole to empty string.\n"
    "3. Reply in concise Chinese with ONLY valid JSON (no markdown fence):\n"
    '{"summary":"<2-4 sentences overview>",'
    '"recommendation":"<factual recommendation & trade-off>",'
    '"recommendedRole":"<role or empty string>",'
    '"comparison":[{"role":"dsh","strengths":["..."],"risks":["..."]}]}'
)
_BARELY_CONFIRMED_RE = re.compile(
    r"^(?:好的|好|行|可以|确认|同意|就这么定|按?(?:方案\s*[A-Za-z0-9]+|第一个|第二个|前者|后者|上面)|continue|ok|yes)[。！!,.，\s]*$",
    re.IGNORECASE,
)
_UNRESOLVED_DISCUSS_HINTS: tuple[str, ...] = (
    "还没定", "未定", "待确认", "不确定", "暂不派工", "先不派工", "先聊聊", "再讨论", "再看看", "先讨论",
)
_EXPLICIT_NO_DISPATCH_HINTS: tuple[str, ...] = (
    "不要派工", "别派工", "不派工", "先不要派", "先别派", "暂不派工", "暂不提交",
    "只比较", "只对比", "先比较", "先对比", "仅讨论", "只讨论", "只分析",
)
_EXPLICIT_UNLOCK_DISPATCH_HINTS: tuple[str, ...] = (
    "可以派工", "开始派工", "发起派工", "按此派工", "确认派工", "批准派工",
    "进入派工", "正式派工", "可以比稿", "开始比稿", "发起比稿", "确认比稿",
    "正式比稿", "确认执行", "立即执行", "可以开始", "定稿派工",
    "解除暂不派工", "取消暂不派工",
)
_UNLOCK_LOCK_PHRASE_RE = re.compile(
    r"(?:取消|解除|去掉|关闭)\s*(?:暂不派工|不派工|仅讨论|只比较|只讨论)(?:限制|锁定|锁)?"
)
_NEGATED_DISPATCH_RE = re.compile(
    r"(?:还|暂|暂时|目前|现在|先|仍|仍然|切|请)?(?:不|没|别|勿|未|并非|尚不|尚未|还不|切勿|禁止|严禁|暂停|暂缓|拒绝|无需|反对|不同意|不允许|不需要)"
    r"(?:要|能|可以|得|准|宜|适合|建议|考虑|急着|准备|打算|应该|到|继续)?\s*(?:现在|立刻|马上|直接|正式|开始|进入|发起|安排|继续)?\s*(?:进行|开始|发起|进入)?\s*(?:派工|比稿|执行|提交)"
)
_CLAUSE_NON_AUTH_RE = re.compile(
    r"(?:是否|能否|能不能|可不可以|什么时候|何时|怎么|为什么|如果|假如|假设|要是|若|虽然|即便|即使|哪怕|就算|讨论一下|聊聊|评估一下|[?？]|(?:的话|吗|呢)\s*$)"
)
_MESSAGE_CONDITION_OR_HESITATION_RE = re.compile(
    r"(?:如果|假如|假设|要是|虽然|即便|即使|哪怕|就算|还没定|未定|待确认|不确定|还没决定|再看看|再讨论|先聊聊|风险太大)"
)
_CLAUSE_NEGATION_RE = re.compile(
    r"(?:不|没|别|勿|未|非|否|难|还不能|不能|不要|暂不|先不|并非|尚不能|尚未|还没|禁止|严禁|暂停|暂缓|拒绝|无需|反对|不同意|不允许|不需要)"
)
_AFFIRMATIVE_UNLOCK_RE = re.compile(
    r"(?:(?:现在|可以|正式|立即|直接|确认|批准|同意|按此|定稿|开始|发起|进入)\s*(?:开始|发起|进入|正式)?(?:派工|比稿)(?!(?:的)?(?:分析|风险|评估|方案|成本|影响|可行性|问题|细节|情况|话))"
    r"|(?:确认|批准|同意|立即|正式)\s*执行(?!(?:的)?(?:分析|风险|评估|方案|成本|影响|可行性|问题|细节|情况|话))"
    r"|(?:确认|按|就按|采用|选定)\s*方案\s*[A-Za-z0-9]+[^\n。；;，,]{0,24}?(?:推进|执行|派工|比稿)(?!(?:的)?(?:分析|风险|评估|方案|成本|影响|可行性|问题|细节|情况|话)))"
)
_CONSTRAINT_LINE_MARKERS: tuple[str, ...] = (
    "要求", "约束", "禁止", "必须", "保留", "严禁", "不要", "不得", "不能", "仅限", "只允许",
)


def _transition_dispatch_lock(msg: str, locked: bool) -> bool:
    """Apply a single user turn to the persistent compare-only/no-dispatch lock."""
    text = msg or ""
    cleaned_for_lock = _UNLOCK_LOCK_PHRASE_RE.sub(" ", text)
    if any(tok in cleaned_for_lock for tok in _EXPLICIT_NO_DISPATCH_HINTS) or _NEGATED_DISPATCH_RE.search(cleaned_for_lock):
        return True
    if not locked:
        return False
    if _MESSAGE_CONDITION_OR_HESITATION_RE.search(cleaned_for_lock) or any(
        tok in cleaned_for_lock for tok in _UNRESOLVED_DISCUSS_HINTS
    ):
        return True
    for raw_clause in re.split(r"[。！!;；，,\n]+", text):
        clause = raw_clause.strip()
        if not clause or _CLAUSE_NON_AUTH_RE.search(clause):
            continue
        if _UNLOCK_LOCK_PHRASE_RE.search(clause):
            rem = _UNLOCK_LOCK_PHRASE_RE.sub(" ", clause).strip()
            if not rem or not _CLAUSE_NEGATION_RE.search(rem):
                return False
        if _AFFIRMATIVE_UNLOCK_RE.search(clause) and not _CLAUSE_NEGATION_RE.search(clause):
            return False
    return True


def _is_dispatch_locked(
    user_turns: Sequence[str],
    *,
    prior_locked: bool = False,
    stateful: bool = False,
) -> bool:
    """Persist explicit/negated no-dispatch lock across follow-up turns until explicitly unlocked."""
    if stateful:
        return _transition_dispatch_lock(user_turns[-1], bool(prior_locked)) if user_turns else bool(prior_locked)
    locked = bool(prior_locked)
    for msg in user_turns:
        locked = _transition_dispatch_lock(msg, locked)
    return locked


def _extract_constraints_from_turns(
    user_turns: Sequence[str],
    prior_constraints: Sequence[str] = (),
) -> list[str]:
    """Accumulate mandatory constraints across full discussion history beyond the rolling window."""
    out: list[str] = []
    for raw in prior_constraints:
        cl = sanitize_draft_text(re.sub(r"\s+", " ", str(raw or "")), max_chars=200)
        if cl and cl not in out:
            out.append(cl)
    for msg in user_turns:
        for seg in re.split(r"[\n。；;，,]+", msg):
            cl = sanitize_draft_text(re.sub(r"\s+", " ", seg), max_chars=200)
            if not cl:
                continue
            for nd in _EXPLICIT_NO_DISPATCH_HINTS:
                cl = cl.replace(nd, " ")
            cl = _NEGATED_DISPATCH_RE.sub(" ", cl)
            cl = _UNLOCK_LOCK_PHRASE_RE.sub(" ", cl)
            cl = re.sub(r"\s+", " ", cl).strip(" ，,；;且并")
            if cl and any(k in cl for k in _CONSTRAINT_LINE_MARKERS) and cl not in out:
                out.append(cl)
    return out[:24]


def advance_discussion_state(
    prior_state: Mapping[str, Any] | None,
    messages: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Deterministically advance durable discussion state (dispatchLocked, constraints, pinnedGoal)."""
    has_prior_state = isinstance(prior_state, Mapping) and ("dispatchLocked" in prior_state)
    prior_locked = bool(prior_state.get("dispatchLocked")) if isinstance(prior_state, Mapping) else False
    prior_constraints: list[str] = []
    if isinstance(prior_state, Mapping) and isinstance(prior_state.get("constraints"), list):
        prior_constraints = [
            sanitize_draft_text(c, max_chars=200)
            for c in prior_state["constraints"]
            if isinstance(c, str) and c.strip()
        ][:24]
    prior_goal = (
        sanitize_draft_text(prior_state.get("pinnedGoal") or "", max_chars=120)
        if isinstance(prior_state, Mapping)
        else ""
    )
    user_turns: list[str] = []
    for turn in messages:
        if isinstance(turn, Mapping) and turn.get("role") == "user" and isinstance(turn.get("content"), str):
            text = sanitize_transcript_text(turn["content"], max_chars=MAX_DISCUSS_TURN_CHARS)
            if text:
                user_turns.append(text)
    next_locked = _is_dispatch_locked(user_turns, prior_locked=prior_locked, stateful=has_prior_state)
    next_constraints = _extract_constraints_from_turns(user_turns, prior_constraints=prior_constraints)
    if not prior_goal and user_turns:
        for msg in user_turns:
            first_line = sanitize_draft_text(msg.splitlines()[0], max_chars=120)
            if first_line and not _BARELY_CONFIRMED_RE.match(first_line):
                prior_goal = first_line
                break
        if not prior_goal:
            prior_goal = sanitize_draft_text(user_turns[-1], max_chars=80)
    return {
        "dispatchLocked": next_locked,
        "constraints": next_constraints,
        "pinnedGoal": prior_goal[:120],
    }

def _unwrap_cli_envelope(obj: Mapping[str, Any], *, depth: int = 0) -> dict[str, Any] | None:
    if depth > 3:
        return None
    status = obj.get("status")
    if isinstance(status, str) and status.strip().upper() == "ERROR":
        return None
    if isinstance(obj.get("response"), Mapping):
        inner = _unwrap_cli_envelope(obj["response"], depth=depth + 1)
        if inner is not None:
            return inner
    if isinstance(obj.get("response"), str) and not any(
        k in obj for k in ("reply", "summary", "subtasks", "recommendation")
    ):
        extracted = _extract_json_object(obj["response"], depth=depth + 1)
        if extracted is not None:
            return extracted
        resp_text = obj["response"].strip()
        if resp_text:
            return {"reply": resp_text}
    return dict(obj)


def _extract_json_object(raw_text: str, *, depth: int = 0) -> dict[str, Any] | None:
    if depth > 3 or not isinstance(raw_text, str) or len(raw_text) > 262144:
        return None
    text = raw_text.strip()
    if not text:
        return None

    def _try_loads(candidate: str) -> dict[str, Any] | None:
        try:
            loaded = json.loads(candidate)
            if isinstance(loaded, dict):
                return _unwrap_cli_envelope(loaded, depth=depth)
        except (ValueError, RecursionError):
            return None
        return None

    direct = _try_loads(text)
    if direct is not None:
        return direct

    for match in re.finditer(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE):
        inner = _try_loads(match.group(1).strip())
        if inner is not None:
            return inner

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            parsed, _ = decoder.raw_decode(text, idx)
            if isinstance(parsed, dict):
                unwrapped = _unwrap_cli_envelope(parsed, depth=depth)
                if unwrapped is not None:
                    return unwrapped
        except (ValueError, RecursionError):
            continue
    return None

def sanitize_transcript_text(
    text: object,
    *,
    max_chars: int = MAX_DISCUSS_TURN_CHARS,
) -> str:
    """Normalize round-trip transcript text: expand tabs, keep ZWJ emoji (Cf), bound length."""
    if not isinstance(text, str):
        return ""
    norm = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    out: list[str] = []
    for ch in norm:
        if ch == "\x00":
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cs") and ch != "\n":
            continue
        out.append(ch)
    cleaned = "".join(out).strip()
    if len(cleaned) > max_chars:
        return cleaned[: max(1, max_chars - 1)].rstrip() + "…"
    return cleaned


def sanitize_draft_text(text: object, *, max_chars: int) -> str:
    """Normalize text destined for protected task drafts (strip remaining C* chars except newline)."""
    transcript = sanitize_transcript_text(text, max_chars=max_chars)
    cleaned = "".join(
        ch for ch in transcript if not (unicodedata.category(ch).startswith("C") and ch != "\n")
    ).strip()
    if len(cleaned) > max_chars:
        return cleaned[: max(1, max_chars - 1)].rstrip()
    return cleaned

def compute_prefix_sha256(static_prefix: str, pinned_spec: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint for static prefix + canonical pinned spec."""
    payload = static_prefix + "\n[PINNED_SPEC]\n" + json.dumps(
        dict(pinned_spec),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def estimate_context_ratio(messages: Iterable[Mapping[str, Any]]) -> float:
    """Estimate current conversation pressure ratio relative to the 28KB / 12-turn discuss budget."""
    turns = list(messages)
    if not turns:
        return 0.0
    wire = json.dumps(turns, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    byte_ratio = len(wire) / 28672.0
    turn_ratio = len(turns) / 12.0
    return round(max(0.0, min(1.0, max(byte_ratio, turn_ratio))), 4)


def _extract_pinned_spec(
    cleaned_messages: list[dict[str, str]],
    *,
    mode: str,
) -> dict[str, Any]:
    """Pin ONLY immutable Turn-1 anchor fields so prefixSha256 never drifts mid-session."""
    user_turns = [t["content"] for t in cleaned_messages if t["role"] == "user"]
    first_user = user_turns[0] if user_turns else ""
    goal = ""
    if first_user:
        first_line = sanitize_draft_text(first_user.splitlines()[0], max_chars=120)
        goal = first_line or sanitize_draft_text(first_user, max_chars=80)
    initial_constraints: list[str] = []
    for seg in re.split(r"[\n。；;，,]+", first_user):
        cl = sanitize_draft_text(re.sub(r"\s+", " ", seg), max_chars=180)
        if cl and any(k in cl for k in _CONSTRAINT_LINE_MARKERS) and not any(
            nd in cl for nd in _EXPLICIT_NO_DISPATCH_HINTS
        ):
            if cl not in initial_constraints:
                initial_constraints.append(cl)
    return {
        "anchor": "turn1",
        "goal": goal,
        "initialConstraints": initial_constraints[:8],
        "candidateRoles": list(DEFAULT_BAKEOFF_POOL),
    }


def _extract_dynamic_carryforward(
    cleaned_messages: list[dict[str, str]],
    *,
    mode: str,
    prior_constraints: Sequence[str] = (),
    dispatch_locked: bool | None = None,
) -> dict[str, Any]:
    """Extract mutable mid-session option selection and later constraints for tail injection."""
    user_turns = [t["content"] for t in cleaned_messages if t["role"] == "user"]
    assistant_turns = [t["content"] for t in cleaned_messages if t["role"] == "assistant"]
    chosen_option = ""
    for msg in reversed(user_turns):
        m = re.search(r"(?:方案\s*[A-Za-z0-9]+|option\s*[A-Za-z0-9]+)", msg, re.IGNORECASE)
        if m:
            chosen_option = re.sub(r"\s+", " ", m.group(0)).strip()
            break
    if chosen_option and assistant_turns:
        tok_norm = chosen_option.replace(" ", "").casefold()
        for asst in reversed(assistant_turns):
            for line in asst.splitlines():
                clean_l = sanitize_draft_text(re.sub(r"\s+", " ", line), max_chars=180)
                if clean_l and tok_norm in clean_l.replace(" ", "").casefold():
                    chosen_option = clean_l
                    break
            if len(chosen_option) > 12:
                break
    constraints = _extract_constraints_from_turns(user_turns, prior_constraints=prior_constraints)
    out: dict[str, Any] = {
        "mode": mode,
        "chosenOption": chosen_option,
        "constraints": constraints,
    }
    if dispatch_locked is not None:
        out["dispatchLocked"] = bool(dispatch_locked)
    return out


def _build_discuss_cli_prompt(
    pinned_spec: Mapping[str, Any],
    messages: list[dict[str, str]],
    *,
    carryforward: Mapping[str, Any] | None = None,
) -> str:
    """Assemble prompt with immutable static prefix first, canonical pinned spec second, dynamic tail last."""
    spec_json = json.dumps(dict(pinned_spec), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    tail_lines = [
        f"{'User' if t['role'] == 'user' else 'Lead'}: {t['content']}"
        for t in messages[-8:]
    ]
    parts = [
        LEAD_DISCUSS_STATIC_PREFIX,
        "\n\n[PINNED_SPEC]\n" + spec_json,
    ]
    if carryforward:
        cf_json = json.dumps(dict(carryforward), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        parts.append("\n\n[CONSTRAINTS_AND_OPTION]\n" + cf_json)
    parts.append("\n\n[CONVERSATION_TAIL]\n" + "\n".join(tail_lines))
    return "".join(parts)


_PEM_BEGIN_RE = _SHARED_PEM_BEGIN_RE
_PEM_END_RE = _SHARED_PEM_END_RE
_UNCLOSED_PEM_RE = re.compile(_PEM_BEGIN_RE.pattern + r".*", re.DOTALL)
_PEM_HEADER_PREFIX_RE = re.compile(r"-----BEGIN(?:\s+[A-Z0-9 ]*)?-{0,5}\Z")
_STREAM_UNSAFE_LINE_RE = re.compile(
    r"[:=]|-----|://|\b(?:bearer|basic|password|passwd|secret|token|dsn|api_?key|"
    r"access_token|client_secret|private_key|authorization|auth_token|secret_key|credential)\b|"
    r"sk-|gh[pousr]_|github_pat_|AKIA|ASIA|AIza|ya29\.|xox[baprs]-|eyJ",
    re.IGNORECASE,
)


def _redact_complete_text(text: str) -> str:
    """Apply full-context secret redaction including unclosed/truncated PEM blocks."""
    out = redact_secrets_only(text)
    if _PEM_BEGIN_RE.search(out):
        out = _UNCLOSED_PEM_RE.sub(_SHARED_REDACTED, out)
    return out


class _StreamingRedactor:
    """Line- and PEM-block-buffered secret redactor for incremental SSE delta emission.

    Shares the exact PEM grammar from readable_diff.py so cross-chunk KV tokens, auth
    headers, URL userinfo, and multiline/tabbed PEM blocks never leak before redaction.
    """

    def __init__(self, emit_fn: Callable[[str], None]) -> None:
        self._emit_fn = emit_fn
        self._buf = ""
        self._in_pem = False

    def _emit_redacted(self, segment: str) -> None:
        if not segment:
            return
        safe = _redact_complete_text(segment)
        if safe:
            self._emit_fn(safe)

    def feed(self, chunk: str) -> None:
        if not chunk:
            return
        self._buf += chunk
        while self._buf:
            if self._in_pem:
                m_end = _PEM_END_RE.search(self._buf)
                if not m_end:
                    break
                block = self._buf[:m_end.end()]
                self._buf = self._buf[m_end.end():]
                self._in_pem = False
                self._emit_redacted(block)
                continue

            m_begin = _PEM_BEGIN_RE.search(self._buf)
            if m_begin:
                if m_begin.start() > 0:
                    self._emit_redacted(self._buf[:m_begin.start()])
                self._buf = self._buf[m_begin.start():]
                self._in_pem = True
                continue

            # Hold an incomplete "-----BEGIN ..." header (including whitespace/tab/newline after BEGIN)
            # until the closing dashes arrive or it proves not to be a PRIVATE KEY header.
            cand_idx = self._buf.rfind("-----BEGIN")
            if cand_idx >= 0 and len(self._buf) - cand_idx < 80 and _PEM_HEADER_PREFIX_RE.fullmatch(self._buf[cand_idx:]):
                nl_before = self._buf.rfind("\n", 0, cand_idx)
                if nl_before >= 0:
                    self._emit_redacted(self._buf[:nl_before + 1])
                    self._buf = self._buf[nl_before + 1:]
                    continue
                break

            nl = self._buf.rfind("\n")
            if nl >= 0:
                self._emit_redacted(self._buf[:nl + 1])
                self._buf = self._buf[nl + 1:]
                continue

            # Incomplete single line: flush up to the last CJK sentence terminator only when
            # the prefix contains no secret-introducing marker.
            last_cjk = max(self._buf.rfind(ch) for ch in ("。", "！", "？", "；"))
            if last_cjk >= 0:
                prefix = self._buf[:last_cjk + 1]
                if not _STREAM_UNSAFE_LINE_RE.search(prefix):
                    self._emit_redacted(prefix)
                    self._buf = self._buf[last_cjk + 1:]
                    continue
            break

    def flush(self) -> None:
        if not self._buf:
            self._in_pem = False
            return
        rem = self._buf
        self._buf = ""
        self._in_pem = False
        self._emit_redacted(rem)

    def reset(self) -> None:
        self._buf = ""
        self._in_pem = False


class _DiscussStreamParser:
    """Incremental parser splitting <thinking>...</thinking>, natural reply, and
    <teamup_meta>{...}</teamup_meta>, while preserving legacy pure-JSON compatibility."""

    _OPEN_THINK = "<thinking>"
    _CLOSE_THINK = "</thinking>"
    _OPEN_META = "<teamup_meta>"
    _CLOSE_META = "</teamup_meta>"
    _RE_OPEN_THINK = re.compile(r"<thinking>", re.IGNORECASE | re.ASCII)
    _RE_CLOSE_THINK = re.compile(r"</thinking>", re.IGNORECASE | re.ASCII)
    _RE_OPEN_META = re.compile(r"<teamup_meta>", re.IGNORECASE | re.ASCII)
    _RE_CLOSE_META = re.compile(r"</teamup_meta>", re.IGNORECASE | re.ASCII)

    _RE_FENCE_LINE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")

    @staticmethod
    def _ascii_lower(s: str) -> str:
        # Length-preserving ASCII case fold (immune to Unicode expansion like İ -> i\u0307)
        return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in s)

    def __init__(
        self,
        *,
        on_thinking: Callable[[str], None] | None = None,
        on_reply: Callable[[str], None] | None = None,
        expect_bakeoff_json: bool = False,
    ) -> None:
        self._on_thinking = on_thinking
        self._on_reply = on_reply
        self._expect_bakeoff_json = bool(expect_bakeoff_json)
        self.state = "start"  # start | thinking | after_thinking | reply | meta | legacy_json
        self._pending = ""
        self._raw_parts: list[str] = []
        self._thinking_parts: list[str] = []
        self._reply_parts: list[str] = []
        self._meta_pending = ""
        self._meta_open_tag = self._OPEN_META
        self._pending_meta_dict: dict[str, Any] | None = None
        self._pending_meta_raw = ""
        self._pending_meta_ws = ""
        self._meta_dict: dict[str, Any] | None = None
        self._legacy_parts: list[str] = []
        self._in_fence_char = ""
        self._in_fence_len = 0
        self._line_buf = ""
        self._after_think_saw_nl = False
        self._open_think_stripped_nl = False

    def _emit_thinking(self, text: str) -> None:
        if not text:
            return
        self._thinking_parts.append(text)
        if self._on_thinking is not None:
            try:
                self._on_thinking(text)
            except Exception:
                pass

    def _update_fence_state(self, text: str) -> None:
        idx = 0
        n = len(text)
        while idx < n:
            nl = text.find("\n", idx)
            if nl < 0:
                self._line_buf += text[idx:]
                if len(self._line_buf) > 512:
                    # Keep prefix for fence detection + parity of backticks for inline code
                    bt_tail = "`" if (self._line_buf.count("`") % 2 == 1) else ""
                    self._line_buf = self._line_buf[:64] + bt_tail
                break
            line = (self._line_buf + text[idx:nl]).rstrip("\r")
            self._line_buf = ""
            m_f = self._RE_FENCE_LINE.match(line)
            if not self._in_fence_char:
                if m_f and (m_f.group(1)[0] == "~" or "`" not in m_f.group(2)):
                    self._in_fence_char = m_f.group(1)[0]
                    self._in_fence_len = len(m_f.group(1))
            else:
                if (
                    m_f
                    and m_f.group(1)[0] == self._in_fence_char
                    and len(m_f.group(1)) >= self._in_fence_len
                    and not m_f.group(2).strip()
                ):
                    self._in_fence_char = ""
                    self._in_fence_len = 0
            idx = nl + 1

    def _emit_reply_raw(self, text: str) -> None:
        if not text:
            return
        self._update_fence_state(text)
        self._reply_parts.append(text)
        if self._on_reply is not None:
            try:
                self._on_reply(text)
            except Exception:
                pass

    def _demote_pending_meta(self) -> None:
        if self._pending_meta_dict is None:
            return
        literal = self._pending_meta_raw + self._pending_meta_ws
        self._pending_meta_dict = None
        self._pending_meta_raw = ""
        self._pending_meta_ws = ""
        if literal:
            self._emit_reply_raw(literal)

    def _emit_reply(self, text: str) -> None:
        if not text:
            return
        if self._pending_meta_dict is not None:
            if not text.strip():
                self._pending_meta_ws += text
                return
            self._demote_pending_meta()
        self._emit_reply_raw(text)

    @classmethod
    def _is_json_fence_start(cls, s: str) -> tuple[str, bool]:
        """Return ('yes' | 'wait' | 'no', is_json) for leading ``` fence detection."""
        low = cls._ascii_lower(s)
        if not low.startswith("`"):
            return "no", False
        if len(low) < 3:
            return ("wait", False) if "```".startswith(low) else ("no", False)
        if not low.startswith("```"):
            return "no", False
        rest = low[3:]
        nl = rest.find("\n")
        if nl < 0:
            # Wait while fence language tag could still be "json" or empty before newline
            stripped = rest.lstrip(" \t")
            if stripped == "" or "json".startswith(stripped) or stripped.startswith("{"):
                return ("wait", False) if len(rest) < 12 else ("no", False)
            return "no", False
        lang = rest[:nl].strip()
        if lang in ("", "json"):
            after = rest[nl + 1:].lstrip(" \t\r\n")
            if not after:
                return "wait", False
            return ("yes", True) if after.startswith("{") else ("no", False)
        return "no", False

    @staticmethod
    def _is_standalone_meta_line_prefix(prefix: str) -> bool:
        """Allowlist for top-level standalone protocol lines: ONLY 0-3 ASCII spaces may precede
        <teamup_meta> on its line (rejects inline prose, list items, blockquotes, inline code,
        4-space/tab indented code blocks)."""
        return len(prefix) <= 3 and prefix.strip(" ") == ""

    @staticmethod
    def _parse_standalone_json_doc(raw: str) -> dict[str, Any] | None:
        """Parse a standalone JSON document (raw `{...}` or a single whole-document ```json fence)
        with ZERO trailing prose after the JSON object/closing fence."""
        s = raw.strip()
        if not s:
            return None
        inner = s
        if s.startswith("```"):
            first_nl = s.find("\n")
            if first_nl < 0:
                return None
            lang = s[3:first_nl].strip().lower()
            if lang not in ("", "json"):
                return None
            rest = s[first_nl + 1:]
            lines = rest.splitlines()
            if not lines or lines[-1].strip() != "```":
                return None
            inner = "\n".join(lines[:-1]).strip()
        if not inner.startswith("{"):
            return None
        try:
            obj, end_idx = json.JSONDecoder().raw_decode(inner)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict) or inner[end_idx:].strip() != "":
            return None
        return obj

    def feed(self, chunk: str) -> None:
        if not chunk:
            return
        self._raw_parts.append(chunk)
        if self.state == "legacy_json":
            self._legacy_parts.append(chunk)
            return
        self._pending += chunk
        while self._pending or (self.state == "meta" and self._meta_pending):
            if self.state in ("start", "after_thinking"):
                if self.state == "after_thinking" and not self._after_think_saw_nl:
                    no_sp = self._pending.lstrip(" \t")
                    if not no_sp:
                        # Wait for either a newline (fresh physical line) or same-line content
                        break
                    if no_sp[0] in ("\r", "\n"):
                        self._after_think_saw_nl = True
                        self._pending = no_sp.lstrip("\r\n")
                        if not self._pending:
                            break
                    else:
                        # Content follows </thinking> on the SAME physical line: not at column 0
                        self._line_buf = "</thinking>"
                        self.state = "reply"
                        continue
                self._pending = self._pending.lstrip("\r\n")
                if not self._pending:
                    break
                if self._pending.startswith("\t") or self._pending.startswith("    "):
                    self.state = "reply"
                    continue
                if self._pending.strip(" ") == "":
                    # Hold 1-3 leading spaces until we see whether a 4th space opens an indented code block
                    break
                lead_sp_len = len(self._pending) - len(self._pending.lstrip(" "))
                if lead_sp_len > 3:
                    self.state = "reply"
                    continue
                trimmed = self._pending[lead_sp_len:]
                low = self._ascii_lower(trimmed)
                if self.state == "start" and low.startswith(self._OPEN_THINK):
                    tail_after_open = trimmed[len(self._OPEN_THINK):]
                    self._open_think_stripped_nl = bool(tail_after_open and tail_after_open[0] in ("\r", "\n"))
                    self._pending = tail_after_open.lstrip("\r\n") if self._open_think_stripped_nl else tail_after_open
                    self.state = "thinking"
                    continue
                if low.startswith(self._OPEN_META):
                    self._meta_open_tag = self._pending[:lead_sp_len] + trimmed[:len(self._OPEN_META)]
                    self._pending = trimmed[len(self._OPEN_META):]
                    self._meta_pending = ""
                    self.state = "meta"
                    continue
                if trimmed.startswith("{"):
                    self._legacy_parts.append(trimmed)
                    self._pending = ""
                    self.state = "legacy_json"
                    break
                fence_status, _ = self._is_json_fence_start(trimmed)
                if fence_status == "yes":
                    self._legacy_parts.append(trimmed)
                    self._pending = ""
                    self.state = "legacy_json"
                    break
                if fence_status == "wait":
                    break
                if (
                    (self.state == "start" and self._OPEN_THINK.startswith(low))
                    or self._OPEN_META.startswith(low)
                ):
                    break
                # Keep leading indentation intact when transitioning to literal reply
                self.state = "reply"
                continue

            if self.state == "thinking":
                # Inside <thinking>, ONLY look for the closing </thinking> tag during streaming so
                # fenced or literal <teamup_meta> examples inside valid thinking NEVER hijack reply_delta
                # regardless of chunk boundaries. Unclosed <thinking> recovery runs solely at EOF in finalize().
                m_close = self._RE_CLOSE_THINK.search(self._pending)
                if m_close:
                    self._emit_thinking(self._pending[:m_close.start()])
                    tail_after_close = self._pending[m_close.end():]
                    self._after_think_saw_nl = bool(tail_after_close and tail_after_close[0] in ("\r", "\n"))
                    self._pending = tail_after_close.lstrip("\r\n") if self._after_think_saw_nl else tail_after_close
                    self.state = "after_thinking"
                    continue
                lt = self._pending.rfind("<")
                if lt >= 0:
                    tail_low = self._ascii_lower(self._pending[lt:])
                    if len(tail_low) < len(self._CLOSE_THINK) and self._CLOSE_THINK.startswith(tail_low):
                        self._emit_thinking(self._pending[:lt])
                        self._pending = self._pending[lt:]
                        break
                self._emit_thinking(self._pending)
                self._pending = ""
                break

            if self.state == "reply":
                if self._in_fence_char:
                    nl_f = self._pending.find("\n")
                    if nl_f >= 0:
                        self._emit_reply(self._pending[:nl_f + 1])
                        self._pending = self._pending[nl_f + 1:]
                        continue
                    self._emit_reply(self._pending)
                    self._pending = ""
                    break

                m_meta = self._RE_OPEN_META.search(self._pending)
                nl_pos = self._pending.find("\n")
                if nl_pos >= 0 and (not m_meta or nl_pos < m_meta.start()):
                    # Process line-by-line first so fenced code block delimiters toggle before inspecting next line
                    self._emit_reply(self._pending[:nl_pos + 1])
                    self._pending = self._pending[nl_pos + 1:]
                    continue
                if m_meta:
                    before_meta = self._pending[:m_meta.start()]
                    # ONLY a standalone top-level line (0-3 leading ASCII spaces) may open protocol metadata;
                    # inline prose, list items, blockquotes, inline code, and indented code stay literal reply text.
                    if not self._is_standalone_meta_line_prefix(self._line_buf + before_meta):
                        self._emit_reply(self._pending[:m_meta.end()])
                        self._pending = self._pending[m_meta.end():]
                        continue
                    self._demote_pending_meta()
                    self._meta_open_tag = before_meta + m_meta.group(0)
                    self._pending = self._pending[m_meta.end():]
                    self._meta_pending = ""
                    self.state = "meta"
                    continue
                lt = self._pending.rfind("<")
                if lt >= 0:
                    tail_low = self._ascii_lower(self._pending[lt:])
                    if (
                        len(tail_low) < len(self._OPEN_META)
                        and self._OPEN_META.startswith(tail_low)
                        and self._is_standalone_meta_line_prefix(self._line_buf + self._pending[:lt])
                    ):
                        # Hold leading 0-3 spaces with partial "<teamup_meta" until complete tag arrives
                        break
                self._emit_reply(self._pending)
                self._pending = ""
                break

            if self.state == "meta":
                self._meta_pending += self._pending
                self._pending = ""
                stripped = self._meta_pending.lstrip()
                if not stripped:
                    break
                if stripped.startswith("{"):
                    # JSON-string-aware boundary detection: decode complete JSON object first
                    # so literal "</teamup_meta>" or "<teamup_meta>" inside JSON string values
                    # never truncate valid metadata.
                    try:
                        parsed_obj, end_idx = json.JSONDecoder().raw_decode(stripped)
                    except json.JSONDecodeError as exc:
                        # Still streaming incomplete JSON at/near EOF -> wait for more bytes
                        if exc.pos >= len(stripped) - 1 or "Unterminated" in exc.msg or "Expecting" in exc.msg:
                            break
                        m_nested = self._RE_OPEN_META.search(self._meta_pending)
                        m_end = self._RE_CLOSE_META.search(self._meta_pending)
                        if m_nested and (not m_end or m_nested.start() < m_end.start()):
                            # Return to normal reply state so the secondary <teamup_meta> undergoes
                            # the exact same standalone-line & fence qualification check.
                            prose = self._meta_pending[:m_nested.start()]
                            rest_from_nested = self._meta_pending[m_nested.start():]
                            self._meta_pending = ""
                            self._emit_reply(self._meta_open_tag + prose)
                            self._pending = rest_from_nested
                            self.state = "reply"
                            continue
                        if m_end:
                            candidate_body = self._meta_pending[:m_end.start()]
                            rest_after = self._meta_pending[m_end.end():]
                            self._meta_pending = ""
                            self._emit_reply(f"{self._meta_open_tag}{candidate_body}{m_end.group(0)}")
                            self._pending = rest_after
                            self.state = "reply"
                            continue
                        break
                    lead_ws = self._meta_pending[:len(self._meta_pending) - len(stripped)]
                    after = stripped[end_idx:]
                    after_l = after.lstrip()
                    after_low = self._ascii_lower(after_l)
                    if after_low.startswith(self._CLOSE_META):
                        close_tag = after_l[:len(self._CLOSE_META)]
                        inner_ws = after[:len(after) - len(after_l)]
                        raw_block = f"{self._meta_open_tag}{lead_ws}{stripped[:end_idx]}{inner_ws}{close_tag}"
                        if isinstance(parsed_obj, dict):
                            self._pending_meta_dict = parsed_obj
                            self._pending_meta_raw = raw_block
                            self._pending_meta_ws = ""
                        else:
                            self._emit_reply(raw_block)
                        self._meta_pending = ""
                        self._pending = after_l[len(self._CLOSE_META):]
                        self.state = "reply"
                        continue
                    if not after_l or (len(after_low) < len(self._CLOSE_META) and self._CLOSE_META.startswith(after_low)):
                        break
                    # Non-whitespace text between JSON object and </teamup_meta> is malformed protocol:
                    # keep verbatim as literal reply text and NEVER promote to control metadata.
                    m_nested_after = self._RE_OPEN_META.search(after)
                    m_end_after = self._RE_CLOSE_META.search(after)
                    if m_nested_after and (not m_end_after or m_nested_after.start() < m_end_after.start()):
                        # Route secondary <teamup_meta> back through canonical reply-state qualification
                        self._emit_reply(f"{self._meta_open_tag}{lead_ws}{stripped[:end_idx]}{after[:m_nested_after.start()]}")
                        self._pending = after[m_nested_after.start():]
                        self._meta_pending = ""
                        self.state = "reply"
                        continue
                    if m_end_after:
                        raw_block = f"{self._meta_open_tag}{lead_ws}{stripped[:end_idx]}{after[:m_end_after.end()]}"
                        self._emit_reply(raw_block)
                        self._meta_pending = ""
                        self._pending = after[m_end_after.end():]
                        self.state = "reply"
                        continue
                    break

                m_nested = self._RE_OPEN_META.search(self._meta_pending)
                m_end = self._RE_CLOSE_META.search(self._meta_pending)
                # If prose mentioned <teamup_meta> and a real <teamup_meta> appears before </teamup_meta>,
                # flush the prose up to the new <teamup_meta> as reply first.
                if m_nested and (not m_end or m_nested.start() < m_end.start()):
                    # Route secondary <teamup_meta> back through canonical reply-state qualification
                    # so inline/fenced/indented examples after a literal opener are never promoted.
                    prose = self._meta_pending[:m_nested.start()]
                    rest_from_nested = self._meta_pending[m_nested.start():]
                    self._meta_pending = ""
                    self._emit_reply(self._meta_open_tag + prose)
                    self._pending = rest_from_nested
                    self.state = "reply"
                    continue
                if m_end:
                    candidate_body = self._meta_pending[:m_end.start()]
                    rest_after = self._meta_pending[m_end.end():]
                    self._meta_pending = ""
                    cand_trim = candidate_body.strip()
                    parsed_m = _extract_json_object(cand_trim) if cand_trim.startswith("{") else None
                    raw_block = f"{self._meta_open_tag}{candidate_body}{m_end.group(0)}"
                    if parsed_m is not None:
                        self._pending_meta_dict = parsed_m
                        self._pending_meta_raw = raw_block
                        self._pending_meta_ws = ""
                    else:
                        # Literal prose mention like "<teamup_meta>...</teamup_meta>" without JSON
                        self._emit_reply(raw_block)
                    self._pending = rest_after
                    self.state = "reply"
                    continue
                break

    def finalize(self) -> tuple[str, str, dict[str, Any] | None]:
        thinking_so_far = "".join(self._thinking_parts).strip()
        if self.state == "legacy_json":
            raw_leg = "".join(self._legacy_parts).strip()
            parsed = self._parse_standalone_json_doc(raw_leg)
            if parsed is not None and (
                isinstance(parsed.get("reply"), str)
                or (self._expect_bakeoff_json and ("summary" in parsed or "comparison" in parsed))
            ):
                t_val = str(parsed.get("thinking") or "").strip()
                combined_t = "\n".join(p for p in (thinking_so_far, t_val) if p).strip()
                r_val = str(parsed.get("reply") or "").strip()
                return combined_t, r_val, parsed
            # Not a standalone discuss/bakeoff envelope (e.g. a JSON code fence followed by prose)
            sub = _DiscussStreamParser(expect_bakeoff_json=self._expect_bakeoff_json)
            sub.state = "reply"
            sub.feed(raw_leg)
            _, r_sub, m_sub = sub.finalize()
            if r_sub:
                self._emit_reply(r_sub)
            return thinking_so_far, r_sub, m_sub

        if self.state in ("start", "after_thinking", "reply") and self._pending:
            self._emit_reply(self._pending)
            self._pending = ""
        elif self.state == "thinking":
            if self._pending:
                self._emit_thinking(self._pending)
                self._pending = ""
            # Confirmed EOF without </thinking>: run canonical standalone-line parser on the
            # complete unclosed thinking body so fenced/inline examples stay literal while a
            # genuine trailing standalone <teamup_meta> is recovered identically across all chunkings.
            raw_unclosed = "".join(self._thinking_parts)
            sub_t = _DiscussStreamParser(expect_bakeoff_json=self._expect_bakeoff_json)
            sub_t.state = "reply"
            if not self._open_think_stripped_nl:
                sub_t._line_buf = self._OPEN_THINK
            sub_t.feed(raw_unclosed)
            _, sub_body, sub_meta = sub_t.finalize()
            if sub_meta is not None:
                self._thinking_parts = [sub_body] if sub_body else []
                self._meta_dict = sub_meta
        elif self.state == "meta" and self._meta_pending:
            # Unclosed <teamup_meta> at EOF is incomplete protocol syntax: keep verbatim as
            # literal reply text and NEVER promote it to authoritative control metadata.
            raw_meta_full = self._meta_pending
            self._meta_pending = ""
            self._emit_reply(self._meta_open_tag + raw_meta_full)

        if self._pending_meta_dict is not None:
            self._meta_dict = self._pending_meta_dict
            self._pending_meta_dict = None
            self._pending_meta_raw = ""
            self._pending_meta_ws = ""

        thinking_text = "".join(self._thinking_parts).strip()
        reply_text = "".join(self._reply_parts).strip()
        meta_dict = self._meta_dict

        if not reply_text and thinking_text:
            reply_text = thinking_text
            thinking_text = ""

        return thinking_text, reply_text, meta_dict


def _extract_codex_reasoning_text(item: Mapping[str, Any]) -> str:
    txt = item.get("text")
    if isinstance(txt, str) and txt.strip():
        return txt.strip()
    summary = item.get("summary")
    if isinstance(summary, list):
        parts: list[str] = []
        for s in summary:
            if isinstance(s, str) and s.strip():
                parts.append(s.strip())
            elif isinstance(s, Mapping):
                st = s.get("text") or s.get("summary_text")
                if isinstance(st, str) and st.strip():
                    parts.append(st.strip())
        return "\n".join(parts).strip()
    return ""
