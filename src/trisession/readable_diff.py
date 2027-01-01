from __future__ import annotations

import ast
from difflib import unified_diff
from itertools import islice, zip_longest
import json
import math
from pathlib import Path
import re
import textwrap
from time import monotonic

from .attempt_worktree import GitOutputLimitError, _git

MAX_FILES = 16
MAX_BLOB_BYTES = 128 * 1024
MAX_BLOB_LINES = 2500
MAX_DIFF_BYTES = 256 * 1024
MAX_ROWS = 4000
TRUNCATED_LINE = "... [truncated: use --file <path> for full file diff]"
OMISSION_REASONS = frozenset(("non_text", "ambiguous_redaction", "blob_limit", "diff_budget"))
_GIT_SECONDS = 8.0

_RAW_ENTRY = re.compile(
    rb":(000000|100644|100755|120000) (000000|100644|100755|120000) "
    rb"([a-f0-9]{40}|[a-f0-9]{64}) ([a-f0-9]{40}|[a-f0-9]{64}) ([AMD])"
)
_OID_RE = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
_TYPES = frozenset({
    ".c", ".cfg", ".cjs", ".conf", ".cpp", ".css", ".env", ".go", ".h", ".html",
    ".ini", ".java", ".js", ".json", ".jsx", ".md", ".mjs", ".py", ".rs", ".sh",
    ".sql", ".toml", ".ts", ".tsx", ".txt", ".yaml", ".yml",
})
_STATUS = {b"A": "added", b"D": "deleted", b"M": "modified"}
_HUNK_RE = re.compile(r"@@ -([0-9]+)(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@")
_REDACTED = "[SECRET_REDACTED]"

_PEM_BEGIN_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY(?:\s+BLOCK)?-----")
_PEM_END_RE = re.compile(r"-----END\s+[A-Z0-9 ]*PRIVATE KEY(?:\s+BLOCK)?-----")

_SENSITIVE_WORD_PATTERN = (
    r"(?:password|passwd|secret|token|dsn|api[_-]?key|apikey|access[_-]?token|"
    r"client[_-]?secret|private[_-]?key|authorization|auth[_-]?token|secret[_-]?key|credential)"
)
_SENSITIVE_KEY_RE = re.compile(_SENSITIVE_WORD_PATTERN, re.IGNORECASE)
_LLM_TOKEN_METRIC_KEYS = frozenset((
    "tokens",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "thinking_tokens",
    "reasoning_tokens",
    "cached_tokens",
    "cached_input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "prompt_tokens",
    "completion_tokens",
    "max_tokens",
    "max_output_tokens",
    "token_count",
))
_LLM_TOKEN_METRIC_KEYS = _LLM_TOKEN_METRIC_KEYS | frozenset(
    f"{key}_details" for key in _LLM_TOKEN_METRIC_KEYS if key.endswith("_tokens")
)
_COMPACT_LLM_TOKEN_METRIC_KEYS = frozenset(key.replace("_", "") for key in _LLM_TOKEN_METRIC_KEYS)
_NUMERIC_TOKEN_METRIC_KEYS = frozenset(
    name for key in _LLM_TOKEN_METRIC_KEYS for name in (key, key.replace("_", ""))
)
_SAFE_TOKEN_NUMERIC_CONFIG_RE = re.compile(
    r"^(?:[a-z0-9]+_)*token_(?:[a-z0-9]+_)*(?:ttl|timeout|grace|length|limit|max|min|count|size)(?:_[a-z0-9]+)*$"
)
_EXTRA_SENSITIVE_USAGE_SUBKEY_RE = re.compile(
    r"(?:^|_)(?:pin|otp|auth|cookie|session|bearer|jwt|cred|credential|hash|salt|pass|pwd|password|secret|key|cert|sig|priv|private)(?:$|_)",
    re.IGNORECASE,
)


def _normalize_token_metric_key(key: str) -> str:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key.strip())
    return spaced.replace("-", "_").casefold()


def _is_llm_token_metric_key(key: str | None) -> bool:
    if not key:
        return False
    normalized = _normalize_token_metric_key(key)
    if normalized in _LLM_TOKEN_METRIC_KEYS:
        return True
    return normalized.replace("_", "") in _COMPACT_LLM_TOKEN_METRIC_KEYS

_STRING_PREFIX_RE_PART = r"(?:[rRuUbBfF]|[fF][rR]|[rR][fF]|[bB][rR]|[rR][bB])"
_TRIPLE_QUOTE_START_RE = re.compile(
    rf'^({_STRING_PREFIX_RE_PART}?)("""|\'\'\')(.*)$'
)
_SINGLE_QUOTE_START_RE = re.compile(
    rf'^({_STRING_PREFIX_RE_PART}?)(["\'])'
)
_CODE_SUFFIXES = frozenset({
    ".c", ".cjs", ".cpp", ".go", ".h", ".java", ".js", ".json", ".jsx", ".mjs", ".py", ".rs", ".ts", ".tsx",
})
_COLON_SEP_RE = re.compile(r"[ \t]*:[ \t]*")
_UNQUOTED_JSON_VAL_RE = re.compile(r"[^\s,}\]]+")
_YAML_KV_RE = re.compile(
    r'^([ \t]*(?:-[ \t]+)?)'
    r'("(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'|[^ \t"\':\r\n][^:\r\n]*)'
    r'(:[ \t]*)(.*)$'
)
_ASSIGN_KV_HEAD_RE = re.compile(
    r'(?<![A-Za-z0-9_?&-])([A-Za-z0-9_-]+)'
    r'([ \t]*(?:={2,3}|:?=|:)[ \t]*)',
)
_ASSIGN_KV_VAL_RE = re.compile(
    rf'(?:{_STRING_PREFIX_RE_PART}?(?:"(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\')|`(?:\\.|[^`\\\r\n])*`|[^\s,;"\\\'`]+)',
)
_UNCLOSED_KV_HEAD_RE = re.compile(
    r'(?<![A-Za-z0-9_?&-])([A-Za-z0-9_-]+)'
    r'([ \t]*(?::?=|:)[ \t]*)',
)
_UNCLOSED_KV_VAL_RE = re.compile(
    rf'(?:{_STRING_PREFIX_RE_PART}?["\'][^\r\n]*)',
)
_ASSIGN_START_RE = re.compile(
    r'^([ \t]*(?:(?:export|const|let|var|readonly)[ \t]+)*)([A-Za-z0-9_\\{}-]+)'
    r'([ \t]*(?::?=|:)[ \t]*)(.*)$',
    re.IGNORECASE,
)
_PY_NON_SECRET_TUPLE_KEYS = frozenset((
    "dedup_key", "is_quoted_key", "quoted_key", "cache_key",
    "sort_key", "group_key", "primary_key", "foreign_key",
    "row_key", "entry_key", "item_key",
))
_URL_USERINFO_RE = re.compile(
    r'([a-zA-Z][a-zA-Z0-9+.-]{0,31}://)([^\s:/@"\'<>]+):([^\s/@"\'<>]+)@'
)
_URL_QUERY_SECRET_RE = re.compile(
    r'([?&])([A-Za-z0-9_-]+)(=)'
    r'(?:"(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'|["\'][^&\s<>#]+|[^&\s"\'<>#]+)',
)
_AUTH_HEADER_SCHEME_RE = re.compile(
    r'(\b(?:Proxy-)?Authorization\s*:\s*)(?:[A-Za-z0-9._-]+\s+)?'
    r'(?:"(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'|`(?:\\.|[^`\\\r\n])*`|[^\s<>]+)',
    re.IGNORECASE,
)
_AUTH_SCHEME_RE = re.compile(
    r'(\b(?:Bearer|Basic)\s+)([A-Za-z0-9._~+/=:-]{6,})',
    re.IGNORECASE,
)
_TOKEN_PATTERNS = (
    re.compile(r'\b(?:[a-z]{1,6}_)?sk[-_](?:proj[-_]|live[-_]|test[-_])?[A-Za-z0-9_-]{12,}\b'),
    re.compile(r'\b(?:pk|rk)[-_](?:live|test)[-_][A-Za-z0-9_-]{12,}\b'),
    re.compile(r'\bgh[pousr]_[A-Za-z0-9_]{12,}\b'),
    re.compile(r'\bgithub_pat_[A-Za-z0-9_]{16,}\b'),
    re.compile(r'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{20,}\b'),
    re.compile(r'\bya29\.[A-Za-z0-9._-]{8,}'),
    re.compile(r'\bxox[baprs]-[0-9A-Za-z-]{10,}\b'),
    re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b'),
)
_PEM_BASE64_LINE_RE = re.compile(
    r'(?<![A-Za-z0-9_+/=-])(?=[A-Za-z0-9+/]*[0-9+/])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9_+/=-])'
)
_YAML_BLOCK_INDICATOR_RE = re.compile(r'^[|>][0-9+-]*(?:\s+#.*)?$|^[0-9]*[|>][+-]?(?:\s+#.*)?$')


def _contains_secret_value_pattern(text: str) -> bool:
    if not text:
        return False
    if _PEM_BEGIN_RE.search(text) or _PEM_END_RE.search(text) or _PEM_BASE64_LINE_RE.search(text):
        return True
    if _AUTH_HEADER_SCHEME_RE.search(text) or _AUTH_SCHEME_RE.search(text):
        return True
    if "://" in text and "@" in text and _URL_USERINFO_RE.search(text):
        return True
    if "?" in text or "&" in text:
        for match in _URL_QUERY_SECRET_RE.finditer(text):
            if _is_sensitive_query_param(match.group(2)):
                return True
    return any(pattern.search(text) for pattern in _TOKEN_PATTERNS)


def _is_numeric_token_metric(key: str | None, value: str) -> bool:
    return bool(key and _is_llm_token_metric_key(key) and re.fullmatch(r"[0-9]+", value))


def _is_safe_token_metric_scalar(key: str | None, value: str) -> bool:
    if not key:
        return False
    if _is_llm_token_metric_key(key) and (
        re.fullmatch(r"[0-9]+", value) or value in ("null", "None")
    ):
        return True
    normalized = _normalize_token_metric_key(key)
    if _EXTRA_SENSITIVE_USAGE_SUBKEY_RE.search(normalized):
        return False
    if not _SAFE_TOKEN_NUMERIC_CONFIG_RE.fullmatch(normalized):
        return False
    return bool(re.fullmatch(r"[0-9]+", value))


def _is_sensitive_key_name(key: str | None) -> bool:
    if not key:
        return False
    if _is_llm_token_metric_key(key):
        return True
    return bool(_SENSITIVE_KEY_RE.search(key))


def _is_safe_token_usage_leaf(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return False
        return value >= 0
    return False


def _is_safe_token_usage_object_key(key: str) -> bool:
    if _is_llm_token_metric_key(key):
        return True
    normalized = _normalize_token_metric_key(key)
    if normalized.endswith("_details") and _is_llm_token_metric_key(normalized[: -len("_details")]):
        return True
    if _EXTRA_SENSITIVE_USAGE_SUBKEY_RE.search(normalized):
        return False
    return not _SENSITIVE_KEY_RE.search(key)


def _strict_no_dup_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    seen_folded: set[str] = set()
    for k, v in pairs:
        folded = k.casefold()
        if k in out or folded in seen_folded:
            raise ValueError("duplicate key in usage object")
        seen_folded.add(folded)
        out[k] = v
    return out


def _is_safe_token_usage_value(value: object, *, depth: int = 0) -> bool:
    if depth > 8 or not isinstance(value, dict):
        return False
    for raw_key, item in value.items():
        if not isinstance(raw_key, str) or not raw_key or len(raw_key) > 64:
            return False
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", raw_key):
            return False
        if not _is_safe_token_usage_object_key(raw_key):
            return False
        if isinstance(item, dict):
            if not _is_safe_token_usage_value(item, depth=depth + 1):
                return False
        elif not _is_safe_token_usage_leaf(item):
            return False
    return True


_is_safe_token_usage_object = _is_safe_token_usage_value


def _is_safe_token_usage_object_text(text: str) -> bool:
    if not text or not text.startswith("{") or not text.endswith("}"):
        return False
    if len(text) > 65536 or _contains_secret_value_pattern(text):
        return False
    try:
        parsed: object = json.loads(text, object_pairs_hook=_strict_no_dup_json_pairs)
    except Exception:
        return False
    return _is_safe_token_usage_value(parsed)


def _is_sensitive_identifier(key: str) -> bool:
    if not key:
        return False
    if _is_sensitive_key_name(key):
        return True
    return len(key) > 4 and key.casefold().endswith("_key") and all(
        ch.isalnum() or ch == "_" for ch in key[:-4]
    )


def _is_sensitive_query_param(key: str) -> bool:
    if not key:
        return False
    low = key.casefold()
    if low == "key" or _is_sensitive_key_name(key):
        return True
    return len(low) > 4 and (low.endswith("_key") or low.endswith("-key"))


def _redact_url_query_secret(match: re.Match[str]) -> str:
    q_prefix, key, eq = match.groups()
    if not _is_sensitive_query_param(key):
        return match.group(0)
    return f"{q_prefix}{key}{eq}{_REDACTED}"


def _sub_assignment_kv(text: str, *, suffix: str = "") -> str:
    """Linear-time O(N) assignment/KV redactor that never skips embedded secrets after non-sensitive prefixes (e.g. 'Error: api_key=secret')."""
    if not text or (":" not in text and "=" not in text):
        return text
    out: list[str] = []
    pos = 0
    emit_pos = 0
    n = len(text)
    while pos < n:
        head_m = _ASSIGN_KV_HEAD_RE.search(text, pos)
        if head_m is None:
            break
        key, sep = head_m.groups()
        val_start = head_m.end()
        if not _is_sensitive_identifier(key):
            pos = val_start
            continue
        if val_start < n and text[val_start] in ("{", "["):
            end_idx, _open_depth, _closed = _scan_balanced_container(text, val_start)
            if end_idx is not None:
                container = text[val_start : end_idx + 1]
                if (
                    text[val_start] == "{"
                    and _is_llm_token_metric_key(key)
                    and _is_safe_token_usage_object_text(container)
                ):
                    pos = end_idx + 1
                    continue
                out.append(text[emit_pos:val_start])
                out.append(_REDACTED)
                emit_pos = end_idx + 1
                pos = end_idx + 1
                continue
            out.append(text[emit_pos:val_start])
            out.append(_REDACTED)
            emit_pos = n
            pos = n
            continue
        val_m = _ASSIGN_KV_VAL_RE.match(text, val_start)
        if val_m is None:
            pos = val_start
            continue
        value = val_m.group(0)
        if (
            value == _REDACTED
            or _is_safe_token_metric_scalar(key, value)
            or (suffix == ".py" and key in _PY_NON_SECRET_TUPLE_KEYS and sep.strip() in ("==", "==="))
        ):
            pos = val_m.end()
            continue
        out.append(text[emit_pos:val_start])
        out.append(_REDACTED)
        emit_pos = val_m.end()
        pos = val_m.end()
    if emit_pos == 0:
        return text
    out.append(text[emit_pos:])
    return "".join(out)


def _sub_unclosed_kv(text: str) -> str:
    """Linear-time O(N) redactor for unclosed quoted KV values without swallowing secrets after non-sensitive prefixes."""
    if not text or (":" not in text and "=" not in text) or ('"' not in text and "'" not in text):
        return text
    out: list[str] = []
    pos = 0
    emit_pos = 0
    n = len(text)
    while pos < n:
        head_m = _UNCLOSED_KV_HEAD_RE.search(text, pos)
        if head_m is None:
            break
        key, _sep = head_m.groups()
        val_start = head_m.end()
        if not _is_sensitive_identifier(key):
            pos = val_start
            continue
        val_m = _UNCLOSED_KV_VAL_RE.match(text, val_start)
        if val_m is None:
            pos = val_start
            continue
        out.append(text[emit_pos:val_start])
        out.append(_REDACTED)
        emit_pos = val_m.end()
        pos = val_m.end()
    if emit_pos == 0:
        return text
    out.append(text[emit_pos:])
    return "".join(out)


_ESCAPED_KEY_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-\\{}"
)
_ESCAPED_KV_SEP_RE = re.compile(r"[ \t]*(?:={2,3}|:?=|:)[ \t]*")
_ESCAPED_KV_VAL_RE = re.compile(
    rf'(?:{_STRING_PREFIX_RE_PART}?(?:"(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\')'
    rf'|`(?:\\.|[^`\\\r\n])*`'
    rf'|`[^\r\n]*'
    rf'|{_STRING_PREFIX_RE_PART}?["\'][^\r\n]*'
    rf'|[^\s,;"\'`]+)'
)


_HAS_UNICODE_HEX_ESCAPE_RE = re.compile(
    r'\\(?:u[0-9a-fA-F]{4}|u\{[0-9a-fA-F]{1,6}\}|U[0-9a-fA-F]{8}|x[0-9a-fA-F]{2})'
)


def _redact_escaped_assignment_kv(text: str, *, suffix: str = "") -> str:
    """Linear-time O(N) redactor for unquoted keys containing backslashes/escapes (e.g. api\\u005fkey: secret)."""
    if not text or "\\" not in text or (":" not in text and "=" not in text):
        return text
    n = len(text)
    out: list[str] = []
    emit_pos = 0
    i = 0
    while i < n:
        ch = text[i]
        if ch not in (":", "="):
            i += 1
            continue
        sep_m = _ESCAPED_KV_SEP_RE.match(text, i)
        if sep_m is None:
            i += 1
            continue
        # Scan backward over horizontal whitespace, then up to 128 chars of escaped-key token.
        k_end = i
        while k_end > emit_pos and text[k_end - 1] in (" ", "\t"):
            k_end -= 1
        k_start = k_end
        min_start = max(emit_pos, k_end - 128)
        while k_start > min_start and text[k_start - 1] in _ESCAPED_KEY_CHARS:
            k_start -= 1
        raw_key = text[k_start:k_end]
        if "\\" not in raw_key:
            i = sep_m.end()
            continue
        # Skip Windows drive paths like C:\Users\alice\secret\notes: ok unless a real hex/unicode escape appears.
        is_win_drive_path = (
            k_start >= 2
            and text[k_start] == "\\"
            and text[k_start - 1] == ":"
            and text[k_start - 2].isalpha()
            and (k_start == 2 or not (text[k_start - 3].isalnum() or text[k_start - 3] == "_"))
        )
        if is_win_drive_path and not _HAS_UNICODE_HEX_ESCAPE_RE.search(raw_key):
            i = sep_m.end()
            continue
        decoded_key = _decode_single_quoted_key(raw_key)
        is_sensitive = _is_sensitive_identifier(decoded_key) or _is_sensitive_identifier(raw_key)
        if not is_sensitive:
            i = sep_m.end()
            continue
        val_start = sep_m.end()
        if val_start >= n:
            i = n
            break
        if text[val_start] in ("{", "["):
            end_idx, _, _ = _scan_balanced_container(text, val_start)
            if (
                text[val_start] == "{"
                and _is_llm_token_metric_key(decoded_key)
                and end_idx is not None
                and _is_safe_token_usage_object_text(text[val_start : end_idx + 1])
            ):
                i = end_idx + 1
                continue
            next_pos = (end_idx + 1) if end_idx is not None else n
            out.append(text[emit_pos:val_start])
            out.append(_REDACTED)
            emit_pos = next_pos
            i = next_pos
            continue
        val_m = _ESCAPED_KV_VAL_RE.match(text, val_start)
        if val_m is None:
            i = val_start
            continue
        val = val_m.group(0)
        if val == _REDACTED or _is_safe_token_metric_scalar(decoded_key, val):
            i = val_m.end()
            continue
        if suffix == ".py" and decoded_key in _PY_NON_SECRET_TUPLE_KEYS and sep_m.group(0).strip() in ("==", "==="):
            i = val_m.end()
            continue
        out.append(text[emit_pos:val_start])
        out.append(_REDACTED)
        emit_pos = val_m.end()
        i = val_m.end()
    if emit_pos == 0:
        return text
    out.append(text[emit_pos:])
    return "".join(out)


def _is_safe_py_multiline_non_secret_paren(
    lines: list[str],
    start_idx: int,
    *,
    max_lines: int = 40,
) -> bool:
    """Return True iff lines[start_idx..] form a complete, safe Python assignment expression.

    Rejects single-quoted/concatenated string wrappers and 1-element string/bytes/f-string/binop
    tuples (which can hide secrets across lines), while allowing multi-element tuple keys,
    numeric tuples, booleans, and comparisons/boolops.
    """
    collected: list[str] = []
    depth = 0
    end_limit = min(len(lines), start_idx + max_lines)
    for j in range(start_idx, end_limit):
        cur = lines[j]
        collected.append(cur)
        in_q = ""
        k = 0
        while k < len(cur):
            ch = cur[k]
            if in_q:
                if ch == "\\":
                    k += 2
                    continue
                if ch == in_q:
                    in_q = ""
            else:
                if ch == "#":
                    break
                if ch in ('"', "'"):
                    in_q = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
            k += 1
        if j > start_idx and depth <= 0:
            if depth < 0:
                return False
            break
    if depth != 0:
        return False
    try:
        stmt = textwrap.dedent("\n".join(collected))
        tree = ast.parse(stmt)
    except (SyntaxError, ValueError):
        return False
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.Assign):
        return False
    val = tree.body[0].value

    def _is_safe_leaf(node: ast.AST) -> bool:
        if isinstance(node, (ast.Name, ast.Attribute)):
            return True
        if isinstance(node, ast.Constant) and (node.value is None or isinstance(node.value, (bool, int, float))):
            return True
        return False

    def _is_safe_expr(node: ast.AST, *, allow_plain_str: bool) -> bool:
        if _is_safe_leaf(node):
            return True
        if allow_plain_str and isinstance(node, ast.Constant) and isinstance(node.value, str):
            return True
        if isinstance(node, ast.Tuple):
            if len(node.elts) >= 2:
                return all(_is_safe_expr(e, allow_plain_str=allow_plain_str) for e in node.elts)
            if len(node.elts) == 1:
                return _is_safe_expr(node.elts[0], allow_plain_str=False)
            return True
        return False

    if isinstance(val, ast.Tuple):
        # Allow multi-element flat tuples of safe leaves/plain string literals (e.g. ("a", "b")),
        # and 1-element tuples only when the inner value contains no string/bytes/dict/call/f-string.
        if len(val.elts) >= 2:
            return all(
                _is_safe_leaf(e) or (isinstance(e, ast.Constant) and isinstance(e.value, str))
                for e in val.elts
            )
        if len(val.elts) == 1:
            return _is_safe_expr(val.elts[0], allow_plain_str=False)
        return True
    return _is_safe_leaf(val)


def safe_path(path: str) -> str:
    if not isinstance(path, str) or not path:
        raise ValueError("invalid Git path")
    if re.search(r"[:\\\x00-\x1f\x7f]", path):
        raise ValueError("invalid Git path")
    parts = path.split("/")
    if any(part.casefold() in ("", ".", "..", ".git") for part in parts):
        raise ValueError("invalid Git path")
    return path


def _decode_single_quoted_key(inner: str) -> str:
    out: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            if nxt == "u":
                if i + 2 < n and inner[i + 2] == "{":
                    end = inner.find("}", i + 3)
                    if end != -1:
                        hex_part = inner[i + 3 : end]
                        if 1 <= len(hex_part) <= 6 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
                            cp = int(hex_part, 16)
                            if cp <= 0x10FFFF:
                                out.append(chr(cp))
                                i = end + 1
                                continue
                elif i + 6 <= n:
                    hex_part = inner[i + 2 : i + 6]
                    if all(c in "0123456789abcdefABCDEF" for c in hex_part):
                        out.append(chr(int(hex_part, 16)))
                        i += 6
                        continue
            elif nxt == "U" and i + 10 <= n:
                hex_part = inner[i + 2 : i + 10]
                if all(c in "0123456789abcdefABCDEF" for c in hex_part):
                    cp = int(hex_part, 16)
                    if cp <= 0x10FFFF:
                        out.append(chr(cp))
                        i += 10
                        continue
            elif nxt == "x" and i + 4 <= n:
                hex_part = inner[i + 2 : i + 4]
                if all(c in "0123456789abcdefABCDEF" for c in hex_part):
                    out.append(chr(int(hex_part, 16)))
                    i += 4
                    continue
            elif nxt in "01234567":
                oct_end = i + 2
                while oct_end < min(n, i + 4) and inner[oct_end] in "01234567":
                    oct_end += 1
                cp = int(inner[i + 1 : oct_end], 8)
                if cp <= 0xFF:
                    out.append(chr(cp))
                    i = oct_end
                    continue
            elif nxt in ("'", '"', "\\", "/"):
                out.append(nxt)
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _decode_key_token(raw_key: str) -> tuple[str | None, bool]:
    stripped = raw_key.strip()
    has_escape = "\\u" in stripped or "\\U" in stripped or "\\x" in stripped
    if stripped.startswith('"') and stripped.endswith('"') and len(stripped) >= 2:
        try:
            decoded = json.loads(stripped)
            return (decoded if isinstance(decoded, str) else None), False
        except Exception:
            return _decode_single_quoted_key(stripped[1:-1]), ("\\" in stripped)
    if stripped.startswith("'") and stripped.endswith("'") and len(stripped) >= 2:
        return _decode_single_quoted_key(stripped[1:-1]), has_escape
    if "\\" in stripped:
        return _decode_single_quoted_key(stripped), has_escape
    return stripped, has_escape


def _scan_quoted_end(text: str, start: int, quote_ch: str) -> int | None:
    pos = start + 1
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch == "\\":
            pos += 2
            continue
        if ch == quote_ch:
            return pos
        pos += 1
    return None


def _scan_balanced_container(text: str, start: int) -> tuple[int | None, int, bool]:
    opener = text[start]
    stack = ["}" if opener == "{" else "]" if opener == "[" else ")"]
    pos = start + 1
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch in ('"', "'"):
            q_end = _scan_quoted_end(text, pos, ch)
            if q_end is None:
                return None, len(stack), False
            pos = q_end + 1
            continue
        if ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch == "(":
            stack.append(")")
        elif ch in ("}", "]", ")"):
            if not stack or stack[-1] != ch:
                return None, len(stack), True
            stack.pop()
            if not stack:
                return pos, 0, False
        pos += 1
    return None, len(stack), False


def _is_kv_key_context(text: str, quote_start: int, *, suffix: str = "") -> bool:
    """O(1) backward check: return False only after a comparison/value operator (not a KV key)."""
    j = quote_start - 1
    while j >= 0 and text[j] in (" ", "\t"):
        j -= 1
    if j < 0:
        return True
    # Fast path for the common JSON/dict/YAML delimiters.
    if text[j] in ("{", ",", "[", "(", "-", "+", ";", "?"):
        return True
    # Skip at most 2 ASCII Python string-prefix characters (e.g. b"...", rf"...") on a non-ident boundary.
    p = j
    if text[p] in "rRuUbBfF":
        if p == 0 or not (text[p - 1].isalnum() or text[p - 1] == "_"):
            p -= 1
        elif (
            p >= 1
            and text[p - 1] in "rRuUbBfF"
            and (p == 1 or not (text[p - 2].isalnum() or text[p - 2] == "_"))
            and text[p - 1 : p + 1].lower() in ("fr", "rf", "br", "rb")
        ):
            p -= 2
        while p >= 0 and text[p] in (" ", "\t"):
            p -= 1
    if p < 0:
        return True
    ch = text[p]
    if ch == "=":
        # Reject ==, ===, !=, !==, <=, >=, and plain = (but allow JS arrow => handled above since ch is '>' not '=').
        return False
    if ch in ("n", "s", "t"):
        # Check exact lowercase keywords 'in', 'is', 'not' preceded by a non-identifier boundary.
        for kw in ("in", "is", "not"):
            klen = len(kw)
            kstart = p - klen + 1
            if kstart >= 0 and text[kstart : p + 1] == kw:
                if kstart == 0 or not (text[kstart - 1].isalnum() or text[kstart - 1] == "_"):
                    return False
    if suffix in _CODE_SUFFIXES and suffix != ".json" and ch == "e":
        # In non-JSON code files, `case 'token_delta':` is a switch label, not a JSON KV key.
        kstart = p - 3
        if kstart >= 0 and text[kstart : p + 1] == "case":
            if kstart == 0 or not (text[kstart - 1].isalnum() or text[kstart - 1] == "_"):
                return False
    return True


def _redact_json_kv_line_ex(text: str, *, suffix: str = "") -> tuple[str, bool, int]:
    ambiguous = False
    unclosed_depth = 0
    parts: list[str] = []
    n = len(text)
    i = 0

    while i < n:
        ch = text[i]
        if ch == "\\":
            parts.append(text[i : i + 2])
            i += 2
            continue
        if ch not in ('"', "'"):
            parts.append(ch)
            i += 1
            continue

        key_end = _scan_quoted_end(text, i, ch)
        if key_end is None:
            parts.append(text[i:])
            break

        raw_key = text[i : key_end + 1]
        sep_m = _COLON_SEP_RE.match(text, key_end + 1)
        if sep_m is None or not _is_kv_key_context(text, i, suffix=suffix):
            inner = raw_key[1:-1]
            if ":" in inner and ('"' in inner or "'" in inner):
                # Inspect JSON/dict text embedded inside an outer string literal (e.g. CFG = '{...}').
                inner_redacted, inner_ambig, inner_depth = _redact_json_kv_line_ex(
                    inner.replace('\\"', '"') if '\\"' in inner and '"' not in inner.replace('\\"', '') else inner
                )
                if inner_ambig:
                    ambiguous = True
                if inner_depth > 0:
                    unclosed_depth = max(unclosed_depth, inner_depth)
                parts.append(f"{ch}{inner_redacted}{ch}")
            else:
                parts.append(raw_key)
            i = key_end + 1
            continue

        sep = sep_m.group(0)
        decoded_key, key_ambig = _decode_key_token(raw_key)
        if key_ambig:
            ambiguous = True
        if decoded_key is None or not _is_sensitive_key_name(decoded_key):
            parts.append(raw_key)
            parts.append(sep)
            i = sep_m.end()
            continue

        val_start = sep_m.end()
        if val_start >= n:
            ambiguous = True
            parts.append(f"{raw_key}{sep}{_REDACTED}")
            i = n
            break

        vch = text[val_start]
        if vch in ("{", "["):
            end_idx, open_depth, _ = _scan_balanced_container(text, val_start)
            if (
                vch == "{"
                and _is_llm_token_metric_key(decoded_key)
                and end_idx is not None
                and _is_safe_token_usage_object_text(text[val_start : end_idx + 1])
            ):
                parts.append(text[i : end_idx + 1])
                i = end_idx + 1
                continue
            parts.append(f"{raw_key}{sep}{_REDACTED}")
            if end_idx is not None:
                i = end_idx + 1
            else:
                ambiguous = True
                unclosed_depth = max(unclosed_depth, open_depth)
                i = n
                break
        elif vch in ('"', "'"):
            q_end = _scan_quoted_end(text, val_start, vch)
            val_rep = f"{vch}{_REDACTED}{vch}"
            parts.append(f"{raw_key}{sep}{val_rep}")
            if q_end is not None:
                i = q_end + 1
            else:
                ambiguous = True
                i = n
                break
        else:
            val_m = _UNQUOTED_JSON_VAL_RE.match(text, val_start)
            tail = text[val_m.end():] if val_m is not None else ""
            safe_tail = bool(re.match(r"^(?:$|[ \t]*(?:[,;}\]]+|(?://|#).*|$))", tail))
            if val_m is not None and safe_tail and _is_safe_token_metric_scalar(decoded_key, val_m.group(0)):
                parts.append(f"{raw_key}{sep}{val_m.group(0)}")
            else:
                parts.append(f"{raw_key}{sep}{_REDACTED}")
            if val_m is not None:
                i = val_m.end()
            else:
                ambiguous = True
                i = val_start

    return "".join(parts), ambiguous, unclosed_depth


def _redact_json_kv_line(text: str) -> tuple[str, bool]:
    out, ambiguous, _ = _redact_json_kv_line_ex(text)
    return out, ambiguous


def _redact_line_checked_ex(text: str, *, suffix: str = "") -> tuple[str, bool, int]:
    if not text:
        return text, False, 0
    out = _PEM_BEGIN_RE.sub(_REDACTED, text)
    out = _PEM_END_RE.sub(_REDACTED, out)
    if "://" in out and "@" in out:
        out = _URL_USERINFO_RE.sub(rf"\1{_REDACTED}@", out)
    if "?" in out or "&" in out:
        out = _URL_QUERY_SECRET_RE.sub(_redact_url_query_secret, out)
    if '"' in out or "'" in out:
        out, json_ambig, unclosed_depth = _redact_json_kv_line_ex(out, suffix=suffix)
    else:
        json_ambig, unclosed_depth = False, 0
    out = _AUTH_HEADER_SCHEME_RE.sub(rf"\1{_REDACTED}", out)
    out = _AUTH_SCHEME_RE.sub(rf"\1{_REDACTED}", out)
    out = _redact_escaped_assignment_kv(out, suffix=suffix)
    out = _sub_assignment_kv(out, suffix=suffix)
    for pat in _TOKEN_PATTERNS:
        out = pat.sub(_REDACTED, out)
    out = _PEM_BASE64_LINE_RE.sub(_REDACTED, out)
    return out, json_ambig, unclosed_depth


def _redact_line_checked(text: str) -> tuple[str, bool]:
    out, json_ambig, _ = _redact_line_checked_ex(text)
    return out, json_ambig


def redact(text: str) -> str:
    redacted, _ = _redact_line_checked(text)
    return redacted


def _redact_secrets_in_segment(seg: str) -> str:
    if not seg:
        return seg
    out = _URL_USERINFO_RE.sub(rf"\1{_REDACTED}@", seg) if ("://" in seg and "@" in seg) else seg
    if "?" in out or "&" in out:
        out = _URL_QUERY_SECRET_RE.sub(_redact_url_query_secret, out)
    if '"' in out or "'" in out:
        out, _, _ = _redact_json_kv_line_ex(out)
    out = _AUTH_HEADER_SCHEME_RE.sub(rf"\1{_REDACTED}", out)
    out = _AUTH_SCHEME_RE.sub(rf"\1{_REDACTED}", out)
    out = _redact_escaped_assignment_kv(out)
    out = _sub_assignment_kv(out)
    out = _sub_unclosed_kv(out)
    for pat in _TOKEN_PATTERNS:
        out = pat.sub(_REDACTED, out)
    return out


_MULTILINE_SENSITIVE_YAML_RE = re.compile(
    r"""^([ \t]*)(["']?[A-Za-z_][A-Za-z0-9_.-]*["']?)([ \t]*:[ \t]*)(?:#.*)?$"""
)


def _unclosed_sensitive_container_depth(line: str) -> int:
    """Return >0 open bracket depth if line has a sensitive key opening an unclosed `{`/`[`."""
    if "{" not in line and "[" not in line:
        return 0
    for m in re.finditer(r"""(["']?)([A-Za-z_][A-Za-z0-9_.-]*)\1[ \t]*[:=][ \t]*([{\[])""", line):
        key = m.group(2)
        if not _is_sensitive_key_name(key):
            continue
        end_idx, open_depth, _ = _scan_balanced_container(line, m.start(3))
        if end_idx is None and open_depth > 0:
            return open_depth
    return 0


def _update_container_depth(line: str, depth: int) -> int:
    in_quote = ""
    escaped = False
    for ch in line:
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = ""
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch in ("{", "["):
            depth += 1
        elif ch in ("}", "]"):
            depth = max(0, depth - 1)
            if depth == 0:
                return 0
    return depth


def redact_secrets_only(text: str) -> str:
    """Redact only secrets/credentials into [SECRET_REDACTED], preserving normal prose."""
    if not isinstance(text, str):
        return "" if text is None else str(text)
    if not text:
        return text
    out_lines: list[str] = []
    in_pem = False
    container_depth = 0
    yaml_block_indent: int | None = None
    for line in text.split("\n"):
        if in_pem:
            end_m = _PEM_END_RE.search(line)
            if end_m is not None:
                in_pem = False
                tail = _redact_secrets_in_segment(line[end_m.end():])
                out_lines.append(_REDACTED + tail)
            else:
                out_lines.append(_REDACTED)
            continue

        if container_depth > 0:
            container_depth = _update_container_depth(line, container_depth)
            out_lines.append(_REDACTED)
            continue

        if yaml_block_indent is not None:
            stripped = line.strip()
            if not stripped:
                out_lines.append(line)
                continue
            if _indent_width(line) > yaml_block_indent:
                out_lines.append(_REDACTED)
                continue
            yaml_block_indent = None

        yaml_m = _MULTILINE_SENSITIVE_YAML_RE.match(line)
        if yaml_m is not None:
            raw_k = yaml_m.group(2).strip("\"'")
            if _is_sensitive_key_name(raw_k):
                yaml_block_indent = _indent_width(line)
                out_lines.append(f"{yaml_m.group(1)}{yaml_m.group(2)}{yaml_m.group(3)}{_REDACTED}")
                continue

        unclosed_depth = _unclosed_sensitive_container_depth(line)

        pos = 0
        parts: list[str] = []
        while pos < len(line):
            begin_m = _PEM_BEGIN_RE.search(line, pos)
            if begin_m is None:
                parts.append(_redact_secrets_in_segment(line[pos:]))
                break
            if begin_m.start() > pos:
                parts.append(_redact_secrets_in_segment(line[pos:begin_m.start()]))
            end_m = _PEM_END_RE.search(line, begin_m.end())
            if end_m is not None:
                parts.append(_REDACTED)
                pos = end_m.end()
            else:
                parts.append(_REDACTED)
                in_pem = True
                pos = len(line)
                break
        out_lines.append("".join(parts))
        if not in_pem and unclosed_depth > 0:
            container_depth = unclosed_depth
    return "\n".join(out_lines)


def _indent_width(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _has_closing_triple(rest: str, quote: str, start: int = 3) -> bool:
    idx = start
    n = len(rest)
    while idx < n:
        if rest[idx] == "\\":
            idx += 2
            continue
        if rest.startswith(quote, idx):
            return True
        idx += 1
    return False


def _has_closed_single_quote(rest: str, quote_ch: str) -> bool:
    idx = 1
    n = len(rest)
    while idx < n:
        ch = rest[idx]
        if ch == "\\":
            idx += 2
            continue
        if ch == quote_ch:
            return True
        idx += 1
    return False


def _redact_document_checked(text: str, suffix: str = "") -> tuple[str, bool]:
    if not text:
        return text, False
    ambiguous = False
    if suffix == ".json":
        try:
            json.loads(text)
        except Exception:
            if "\\u" in text or "\\x" in text or _SENSITIVE_KEY_RE.search(text):
                ambiguous = True

    lines = text.split("\n")
    out_lines: list[str] = []
    in_pem = False
    triple_quote: str | None = None
    in_backtick = False
    yaml_block_indent: int | None = None
    plain_yaml_indent: int | None = None
    numeric_yaml_indent: int | None = None
    numeric_yaml_line_index = -1
    numeric_yaml_redacted = ""
    continuation_mode: str | None = None
    bracket_depth = 0

    for line_idx, line in enumerate(lines):
        if in_pem:
            out_lines.append(_REDACTED)
            end_matches = list(_PEM_END_RE.finditer(line))
            if end_matches:
                begin_matches = list(_PEM_BEGIN_RE.finditer(line))
                if not begin_matches or begin_matches[-1].start() < end_matches[-1].start():
                    in_pem = False
            continue
        begin_matches = list(_PEM_BEGIN_RE.finditer(line))
        if begin_matches:
            out_lines.append(_REDACTED)
            end_matches = list(_PEM_END_RE.finditer(line))
            in_pem = (not end_matches) or (begin_matches[-1].start() > end_matches[-1].start())
            continue

        if triple_quote is not None:
            out_lines.append(_REDACTED)
            idx = 0
            while idx < len(line):
                if line[idx] == "\\":
                    idx += 2
                    continue
                if line.startswith(triple_quote, idx):
                    triple_quote = None
                    break
                idx += 1
            continue

        if in_backtick:
            out_lines.append(_REDACTED)
            idx = 0
            while idx < len(line):
                if line[idx] == "\\":
                    idx += 2
                    continue
                if line[idx] == "`":
                    in_backtick = False
                    break
                idx += 1
            continue

        if continuation_mode == "backslash":
            out_lines.append(_REDACTED)
            if not line.rstrip().endswith("\\"):
                continuation_mode = None
            continue

        if continuation_mode == "bracket":
            out_lines.append(_REDACTED)
            bracket_depth += line.count("(") + line.count("[") + line.count("{")
            bracket_depth -= line.count(")") + line.count("]") + line.count("}")
            if bracket_depth <= 0:
                bracket_depth = 0
                continuation_mode = None
            continue

        if yaml_block_indent is not None:
            stripped = line.strip()
            if not stripped:
                out_lines.append("")
                continue
            indent = _indent_width(line)
            is_seq_item = stripped == "-" or stripped.startswith(("- ", "-\t"))
            if indent > yaml_block_indent or (is_seq_item and indent >= yaml_block_indent):
                out_lines.append(_REDACTED)
                continue
            yaml_block_indent = None

        if plain_yaml_indent is not None:
            stripped = line.strip()
            if not stripped:
                out_lines.append("")
                continue
            if _indent_width(line) > plain_yaml_indent:
                ambiguous = True
                out_lines.append(_REDACTED)
                continue
            plain_yaml_indent = None

        if numeric_yaml_indent is not None:
            stripped = line.strip()
            if not stripped:
                out_lines.append("")
                continue
            if _indent_width(line) > numeric_yaml_indent and not re.fullmatch(r"[}\]],?", stripped):
                out_lines[numeric_yaml_line_index] = numeric_yaml_redacted
                out_lines.append(_REDACTED)
                ambiguous = True
                plain_yaml_indent = numeric_yaml_indent
                numeric_yaml_indent = None
                continue
            numeric_yaml_indent = None

        assign_m = _ASSIGN_START_RE.match(line) if ("=" in line or ":" in line) else None
        assign_lhs_decoded = (
            _decode_single_quoted_key(assign_m.group(2))
            if (assign_m and "\\" in assign_m.group(2))
            else (assign_m.group(2) if assign_m else "")
        )
        if assign_m and (_is_sensitive_identifier(assign_lhs_decoded) or _is_sensitive_identifier(assign_m.group(2))):
            lhs_prefix, lhs_key, sep, rhs = assign_m.groups()
            lhs = f"{lhs_prefix}{lhs_key}"
            rhs_strip = rhs.lstrip()
            m_tq = _TRIPLE_QUOTE_START_RE.match(rhs_strip)
            if m_tq:
                q = m_tq.group(2)
                out_lines.append(f"{lhs}{sep}{_REDACTED}")
                if not _has_closing_triple(rhs_strip, q, start=m_tq.end(2)):
                    triple_quote = q
                continue
            if rhs_strip.startswith("`"):
                if _has_closed_single_quote(rhs_strip, "`"):
                    redacted_line, line_ambig, unclosed_depth = _redact_line_checked_ex(line, suffix=suffix)
                    if line_ambig:
                        ambiguous = True
                    if unclosed_depth > 0:
                        ambiguous = True
                        continuation_mode = "bracket"
                        bracket_depth = unclosed_depth
                    out_lines.append(redacted_line)
                else:
                    in_backtick = True
                    out_lines.append(f"{lhs}{sep}{_REDACTED}")
                continue
            if rhs_strip.endswith("\\"):
                ambiguous = True
                continuation_mode = "backslash"
                out_lines.append(f"{lhs}{sep}{_REDACTED}")
                continue
            if rhs_strip.startswith(("(", "[", "{")):
                depth = (
                    rhs_strip.count("(") + rhs_strip.count("[") + rhs_strip.count("{")
                    - rhs_strip.count(")") - rhs_strip.count("]") - rhs_strip.count("}")
                )
                if depth > 0:
                    if (
                        suffix == ".py"
                        and sep.strip() == "="
                        and rhs_strip == "("
                        and lhs.strip() in _PY_NON_SECRET_TUPLE_KEYS
                        and _is_safe_py_multiline_non_secret_paren(lines, line_idx)
                    ):
                        out_lines.append(line)
                        continue
                    ambiguous = True
                    continuation_mode = "bracket"
                    bracket_depth = depth
                    out_lines.append(f"{lhs}{sep}{_REDACTED}")
                    continue
            m_sq = _SINGLE_QUOTE_START_RE.match(rhs_strip)
            if m_sq and not _has_closed_single_quote(rhs_strip[m_sq.start(2):], m_sq.group(2)):
                ambiguous = True
                if sep.strip() == ":":
                    plain_yaml_indent = _indent_width(line)
                out_lines.append(f"{lhs}{sep}{_REDACTED}")
                continue

        yaml_m = _YAML_KV_RE.match(line) if ":" in line else None
        if yaml_m:
            prefix, raw_key, sep, rhs = yaml_m.groups()
            raw_key_strip = raw_key.strip()
            if suffix in _CODE_SUFFIXES and suffix != ".json" and re.match(r"^case[ \t]+", raw_key_strip):
                yaml_m = None
        if yaml_m:
            prefix, raw_key, sep, rhs = yaml_m.groups()
            raw_key_strip = raw_key.strip()
            is_quoted_key = (
                (raw_key_strip.startswith('"') and raw_key_strip.endswith('"'))
                or (raw_key_strip.startswith("'") and raw_key_strip.endswith("'"))
            )
            if is_quoted_key or not any(ch in raw_key_strip for ch in "{[(=;,"):
                decoded_key, key_ambig = _decode_key_token(raw_key)
                if key_ambig:
                    ambiguous = True
                    out_lines.append(f"{prefix}{raw_key}{sep}{_REDACTED}")
                    continue
                rhs_trim = rhs.strip()
                num_rhs_re = (
                    r"([0-9]+)(?:[ \t]*(?:[,;}\]]+|(?://|#).*))?"
                    if suffix in _CODE_SUFFIXES
                    else r"([0-9]+)(?:[ \t]+#.*)?"
                )
                numeric_val_m = re.fullmatch(num_rhs_re, rhs_trim)
                is_safe_metric_value = bool(
                    decoded_key
                    and (
                        (
                            numeric_val_m is not None
                            and _is_safe_token_metric_scalar(decoded_key, numeric_val_m.group(1))
                        )
                        or (
                            _is_llm_token_metric_key(decoded_key)
                            and (
                                _is_safe_token_metric_scalar(decoded_key, rhs_trim)
                                or (rhs_trim.startswith("{") and _is_safe_token_usage_object_text(rhs_trim))
                            )
                        )
                    )
                )
                if decoded_key and _is_sensitive_key_name(decoded_key) and not is_safe_metric_value:
                    if _YAML_BLOCK_INDICATOR_RE.match(rhs_trim) or rhs_trim == "" or rhs_trim.startswith("#"):
                        yaml_block_indent = _indent_width(line)
                        out_lines.append(f"{prefix}{raw_key}{sep}{_REDACTED}")
                        continue
                    if rhs_trim.startswith(("&", "*", "<<")):
                        ambiguous = True
                        out_lines.append(f"{prefix}{raw_key}{sep}{_REDACTED}")
                        continue
                    if rhs_trim.startswith(('"', "'")) and not _has_closed_single_quote(rhs_trim, rhs_trim[0]):
                        ambiguous = True
                        plain_yaml_indent = _indent_width(line)
                        out_lines.append(f"{prefix}{raw_key}{sep}{_REDACTED}")
                        continue
                    if rhs_trim.startswith(("[", "{")) and (
                        rhs_trim.count("[") + rhs_trim.count("{") > rhs_trim.count("]") + rhs_trim.count("}")
                    ):
                        ambiguous = True
                        continuation_mode = "bracket"
                        bracket_depth = (
                            rhs_trim.count("[") + rhs_trim.count("{") - rhs_trim.count("]") - rhs_trim.count("}")
                        )
                        out_lines.append(f"{prefix}{raw_key}{sep}{_REDACTED}")
                        continue
                    if (
                        suffix not in _CODE_SUFFIXES
                        and not rhs_trim.startswith(('"', "'", "[", "{"))
                        and not rhs_trim.endswith((",", ";", "{", "[", "("))
                    ):
                        plain_yaml_indent = _indent_width(line)
                        out_lines.append(f"{prefix}{raw_key}{sep}{_REDACTED}")
                        continue
                elif (
                    decoded_key
                    and _is_sensitive_key_name(decoded_key)
                    and re.fullmatch(r"[0-9]+(?:\s+#.*)?", rhs_trim)
                ):
                    numeric_yaml_indent = _indent_width(line)
                    numeric_yaml_line_index = len(out_lines)
                    numeric_yaml_redacted = f"{prefix}{raw_key}{sep}{_REDACTED}"

        redacted_line, line_ambig, unclosed_depth = _redact_line_checked_ex(line, suffix=suffix)
        if line_ambig:
            ambiguous = True
        if unclosed_depth > 0:
            ambiguous = True
            continuation_mode = "bracket"
            bracket_depth = unclosed_depth
        out_lines.append(redacted_line)

    if in_pem or triple_quote is not None or in_backtick or continuation_mode is not None:
        ambiguous = True

    return "\n".join(out_lines), ambiguous


def redact_document(text: str) -> str:
    redacted, _ = _redact_document_checked(text)
    return redacted


def _git_dir(repo: Path) -> Path:
    dot_git = repo / ".git"
    return dot_git if dot_git.is_dir() else repo


def _changes(git_repo: Path, base: str, commit: str, deadline: float, *, file=None):
    stream = _git(
        git_repo,
        "--literal-pathspecs",
        "diff-tree",
        "--raw",
        "--no-abbrev",
        "-r",
        "-z",
        "--no-renames",
        "--no-commit-id",
        "--no-ext-diff",
        "--no-textconv",
        base,
        commit,
        "--",
        *([file] if file is not None else ()),
        output_limit=64 * 1024,
        deadline=deadline,
    )
    if not stream:
        return
    if not stream.endswith(b"\0"):
        raise ValueError("invalid Git tree changes")
    fields = stream[:-1].split(b"\0")
    if len(fields) % 2 != 0:
        raise ValueError("invalid Git tree changes")
    for idx in range(0, len(fields), 2):
        match = _RAW_ENTRY.fullmatch(fields[idx])
        path = fields[idx + 1].decode("utf-8")
        if not match:
            raise ValueError("invalid Git tree entry")
        safe_path(path)
        old_mode, new_mode, old_id, new_id, status = match.groups()
        expected = b"A" if old_mode == b"000000" else b"D" if new_mode == b"000000" else b"M"
        if (
            status != expected
            or len(old_id) != len(base)
            or len(new_id) != len(commit)
            or (old_id == b"0" * len(base)) != (old_mode == b"000000")
            or (new_id == b"0" * len(commit)) != (new_mode == b"000000")
        ):
            raise ValueError("invalid Git object pair")
        is_symlink = old_mode == b"120000" or new_mode == b"120000"
        if re.fullmatch(r"teamup-headless-[a-f0-9]{20}\.json", path):
            continue
        yield path, old_id, new_id, _STATUS[status], is_symlink


def _batch_blobs(git_repo: Path, changes, deadline: float, max_bytes: int):
    prefixes: dict[bytes, bytes] = {}
    ids: dict[bytes, int] = {}
    for path, old_oid, new_oid, _, is_symlink in changes:
        if is_symlink or Path(path).suffix.casefold() not in _TYPES:
            continue
        for oid in (old_oid, new_oid):
            if oid.strip(b"0"):
                ids[oid] = max_bytes
    if not ids:
        return {}, prefixes
    headers = _git(
        git_repo,
        "cat-file",
        "--batch-check",
        data=b"\n".join(ids) + b"\n",
        output_limit=len(ids) * 128,
        deadline=deadline,
    ).splitlines()
    if len(headers) != len(ids):
        raise ValueError("Git blob headers incomplete")
    candidates: dict[bytes, int] = {}
    for oid, header in zip(ids, headers):
        fields = header.split()
        if len(fields) != 3 or fields[:2] != [oid, b"blob"] or not fields[2].isdigit():
            raise ValueError("invalid Git blob header")
        size = int(fields[2])
        if size <= ids[oid]:
            candidates[oid] = size
        else:
            prefix = _git(git_repo, "cat-file", "blob", oid.decode("ascii"), deadline=deadline,
                          output_limit=ids[oid], allow_prefix=True)
            # Redact only complete lines. An open secret structure still fails closed.
            end = prefix.rfind(b"\n")
            prefixes[oid] = prefix[:end + 1] if end >= 0 else b""
    if not candidates:
        return {}, prefixes
    data = _git(
        git_repo,
        "cat-file",
        "--batch",
        data=b"\n".join(candidates) + b"\n",
        output_limit=sum(candidates.values()) + len(candidates) * 128,
        deadline=deadline,
    )
    blobs: dict[bytes, bytes] = {}
    start = 0
    for oid, size in candidates.items():
        header = oid + b" blob " + str(size).encode("ascii") + b"\n"
        if not data.startswith(header, start):
            raise ValueError("Git blob changed during read")
        start += len(header)
        end = start + size
        if data[end : end + 1] != b"\n":
            raise ValueError("Git blob data incomplete")
        blobs[oid] = data[start:end]
        start = end + 1
    if start != len(data):
        raise ValueError("unexpected Git blob data")
    return blobs, prefixes


def _read_redacted_lines(blobs, prefixes, oid: bytes, suffix: str, max_lines: int):
    if not oid.strip(b"0"):
        return [], False, False
    data = blobs.get(oid, prefixes.get(oid))
    if data is None:
        raise GitOutputLimitError("Git blob exceeds bounded readable diff limit")
    if b"\0" in data:
        raise UnicodeError("binary blob")
    text, ambiguous = _redact_document_checked(data.decode("utf-8"), suffix=suffix)
    if ambiguous:
        return [], True, oid in prefixes
    split = text.split("\n")
    lines = [line + "\n" for line in split[:-1]] + ([split[-1]] if split[-1] else [])
    return lines[:max_lines], False, oid in prefixes or len(lines) > max_lines


def _build_unified_and_rows(
    before: list[str],
    after: list[str],
    display_path: str,
    status: str,
) -> tuple[str, list[dict]]:
    old_path = "/dev/null" if status == "added" else "a/" + display_path
    new_path = "/dev/null" if status == "deleted" else "b/" + display_path
    patch_lines = [
        line.rstrip("\r\n")
        for line in unified_diff(before, after, fromfile=old_path, tofile=new_path, n=3, lineterm="")
    ]
    if not patch_lines:
        return "", []

    rows: list[dict] = []
    deleted: list[tuple[int, str]] = []
    added: list[tuple[int, str]] = []
    old_no = 0
    new_no = 0

    def flush() -> None:
        for old_item, new_item in zip_longest(deleted, added, fillvalue=(None, None)):
            rows.append(
                {
                    "oldNumber": old_item[0],
                    "oldText": old_item[1],
                    "newNumber": new_item[0],
                    "newText": new_item[1],
                }
            )
        deleted.clear()
        added.clear()

    # Skip the two file header lines so body lines starting with '-- ' or '++ ' cannot drift line numbers.
    for line in patch_lines[2:]:
        hunk = _HUNK_RE.match(line)
        if hunk:
            flush()
            old_no = int(hunk.group(1))
            new_no = int(hunk.group(3))
        elif line.startswith("-"):
            deleted.append((old_no, line[1:]))
            old_no += 1
        elif line.startswith("+"):
            added.append((new_no, line[1:]))
            new_no += 1
        elif line.startswith(" "):
            flush()
            rows.append(
                {
                    "oldNumber": old_no,
                    "oldText": line[1:],
                    "newNumber": new_no,
                    "newText": line[1:],
                }
            )
            old_no += 1
            new_no += 1
    flush()
    return "\n".join(patch_lines), rows


def _payload_bytes(files: list[dict], truncated: bool) -> int:
    return len(
        json.dumps(
            {"files": files, "truncated": truncated},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def _numstat(git_repo, base, commit, deadline, *, file=None):
    raw = _git(git_repo, "--literal-pathspecs", "diff", "--numstat", "-z",
               "--no-renames", "--no-ext-diff", "--no-textconv",
               base, commit, "--", *([file] if file is not None else ()),
               deadline=deadline, output_limit=256 * 1024)
    stats = {}
    for row in raw.split(b"\0")[:-1]:
        additions, deletions, path = row.split(b"\t", 2)
        stats[path.decode("utf-8")] = tuple(int(count) if count.isdigit() else 0
                                           for count in (additions, deletions))
    return stats


def fit_readable_file(item, fits):
    """Preserve complete redacted lines before spending the remaining budget on rows."""
    if fits(item):
        return item
    item = {**item, "truncated": True}
    rows = item["rows"]
    item["rows"] = []
    if item["unified"] and not fits(item):
        lines = item["unified"].removesuffix("\n" + TRUNCATED_LINE).splitlines()
        left, right = 0, len(lines)
        while left < right:
            middle = (left + right + 1) // 2
            item["unified"] = "\n".join([*lines[:middle], TRUNCATED_LINE])
            if fits(item):
                left = middle
            else:
                right = middle - 1
        item["unified"] = "\n".join([*lines[:left], TRUNCATED_LINE])
    if not fits(item):
        item.update(unified="", omittedReason="diff_budget")
        if not fits(item):
            return None
    left, right = 0, len(rows)
    while left < right:
        middle = (left + right + 1) // 2
        item["rows"] = rows[:middle]
        if fits(item):
            left = middle
        else:
            right = middle - 1
    item["rows"] = rows[:left]
    return item


def validate_file_selector(value: object) -> str:
    if not isinstance(value, str) or len(value) > 260:
        raise ValueError("bad_diff_query")
    return safe_path(value)


def project_readable_diff(
    repo: Path,
    base: str,
    commit: str,
    *,
    deadline: float | None = None,
    file: str | None = None,
) -> tuple[list[dict], bool]:
    if file is not None:
        validate_file_selector(file)
    if len(base) != len(commit) or not _OID_RE.fullmatch(base) or not _OID_RE.fullmatch(commit):
        raise ValueError("unverified Git range")
    if deadline is None:
        deadline = monotonic() + _GIT_SECONDS
    git_repo = _git_dir(repo)
    parents = _git(
        git_repo,
        "rev-list",
        "--parents",
        "--max-count=1",
        commit,
        "--",
        output_limit=256,
        deadline=deadline,
    )
    if parents.split() != [commit.encode("ascii"), base.encode("ascii")]:
        raise ValueError("handback commit does not descend directly from its frozen base")

    try:
        changed = _changes(git_repo, base, commit, deadline, file=file)
        changes = ([entry for entry in changed if entry[0] == file] if file is not None
                   else list(islice(changed, MAX_FILES + 1)))
        stats = _numstat(git_repo, base, commit, deadline, file=file)
    except GitOutputLimitError:
        if file is not None:
            raise FileNotFoundError("diff_file_not_found") from None
        return [], True
    if file is not None and not changes:
        raise FileNotFoundError("diff_file_not_found")
    truncated = len(changes) > MAX_FILES
    changes = changes[:MAX_FILES]
    max_bytes = MAX_BLOB_BYTES if file is None else 512 * 1024
    max_lines = MAX_BLOB_LINES if file is None else 8000
    blobs, prefixes = _batch_blobs(git_repo, changes, deadline, max_bytes)

    files: list[dict] = []
    total_rows = 0
    for path, old_id, new_id, status, is_symlink in changes:
        if monotonic() >= deadline:
            raise OSError("Git diff deadline expired")
        display_path = redact(path)
        suffix = Path(path).suffix.casefold()
        unified_text, rows, omitted = "", [], None
        if is_symlink or suffix not in _TYPES:
            omitted = "non_text"
        else:
            try:
                before, ambig_before, old_prefix = _read_redacted_lines(blobs, prefixes, old_id, suffix, max_lines)
                after, ambig_after, new_prefix = _read_redacted_lines(blobs, prefixes, new_id, suffix, max_lines)
            except GitOutputLimitError:
                unified_text = TRUNCATED_LINE
                omitted = "blob_limit"
            except UnicodeError:
                omitted = "non_text"
            else:
                if ambig_before or ambig_after:
                    omitted = "ambiguous_redaction"
                else:
                    unified_text, rows = _build_unified_and_rows(before, after, display_path, status)
                    if old_prefix or new_prefix:
                        unified_text = "\n".join(filter(None, (unified_text, TRUNCATED_LINE)))
                        omitted = "blob_limit"
        remaining = max(0, MAX_ROWS - total_rows)
        additions, deletions = stats[path]
        candidate = {
            "path": display_path, "status": status,
            "additions": additions, "deletions": deletions,
            "unified": unified_text, "rows": rows[:remaining],
            "truncated": omitted is not None or len(rows) > remaining,
            **({"omittedReason": omitted} if omitted else {}),
        }
        fitted = fit_readable_file(
            candidate, lambda item: _payload_bytes([*files, item], truncated or item["truncated"])
            <= MAX_DIFF_BYTES - 512,
        )
        if fitted is None:
            truncated = True
            break
        files.append(fitted)
        total_rows += len(fitted["rows"])
        truncated |= fitted["truncated"]
    return files, truncated
