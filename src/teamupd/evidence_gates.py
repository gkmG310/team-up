"""Fail-closed L0-L4 evidence ladder and gate evaluation for Team Up deliveries."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import re
import shlex
from typing import Any

__all__ = [
    "EVIDENCE_LEVELS",
    "normalize_evidence_level",
    "classify_check_level",
    "evaluate_evidence_ladder",
    "check_evidence_gate",
    "format_evidence_badge",
]

EVIDENCE_LEVELS: tuple[str, ...] = ("L0", "L1", "L2", "L3", "L4")
_LEVEL_RANK: dict[str, int] = {lvl: idx for idx, lvl in enumerate(EVIDENCE_LEVELS)}
_VALID_CHECK_LEVELS: frozenset[str] = frozenset({"L1", "L2", "L3"})

_BADGE_LABELS: dict[str, str] = {
    "L0": "L0 · 无有效证据",
    "L1": "L1 · 静态/编译",
    "L2": "L2 · 单测通过",
    "L3": "L3 · 隔离/实机验证",
    "L4": "L4 · 终审放行",
}

_NAME_L3_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:docker|smoke|e2e|end[-_ ]?to[-_ ]?end|container|live[-_ ]?smoke|playwright|cypress)(?:$|[^a-z0-9])"
)
_NAME_L2_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:unittest|unit[-_ ]?tests?|pytest|vitest|jest|mocha|cargo[-_ ]?test|go[-_ ]?test|(?:npm|pnpm|yarn)[-_ ]?test|integration[-_ ]?tests?)(?:$|[^a-z0-9])"
)
_NAME_L1_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:py[-_ ]?compile|tsc|ruff|eslint|mypy|flake8|pylint|pyright|biome|cargo[-_ ]?check|go[-_ ]?vet|lint|typecheck|compile|hygiene)(?:$|[^a-z0-9])"
)
_NAME_PYTEST_RE = re.compile(r"(?i)(?:^|[^a-z0-9])pytest(?:$|[^a-z0-9])")

_L3_EXES: frozenset[str] = frozenset({"docker", "podman", "playwright", "cypress"})
_L2_EXES: frozenset[str] = frozenset({"pytest", "vitest", "jest", "mocha", "unittest"})
_L1_EXES: frozenset[str] = frozenset(
    {"py_compile", "tsc", "ruff", "eslint", "mypy", "flake8", "pylint", "pyright", "biome"}
)
_PYTHON_EXE_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$|^py$")
_INFO_ONLY_FLAGS: frozenset[str] = frozenset({
    "--version",
    "-V",
    "--help",
    "-h",
    "--collect-only",
    "--collectonly",
    "--co",
    "--fixtures",
    "--fixtures-per-test",
    "--funcargs",
    "--markers",
    "--setup-plan",
    "--setup-only",
    "--cache-show",
    "--trace-config",
    "--list",
    "--listtests",
    "--list-tests",
    "-list",
    "--no-run",
    "--show-settings",
    "--showconfig",
})
_INFO_ONLY_FLAG_PREFIXES: tuple[str, ...] = tuple(
    f"{flag.lower()}=" for flag in _INFO_ONLY_FLAGS if flag.startswith("--") or flag == "-list"
)
_ZERO_TESTS_COUNT_KEYS: tuple[str, ...] = (
    "testsRun",
    "tests_run",
    "executedCount",
    "executed_count",
    "ran",
)
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))"
)
_ZERO_TESTS_OUTPUT_RE = re.compile(
    r"(?i)\bno tests ran\b|\bran 0 tests\b|\bcollected 0 items\b|\bno tests to run\b"
)
_COLLECTION_OR_DESELECTED_RE = re.compile(
    r"(?i)\b\d+(?:/\d+)?\s+tests?\s+collected\b|\bcollected\s+\d+\s+items?\b|\b\d+\s+deselected\b"
)
_COLLECT_ONLY_TESTS_LINE_RE = re.compile(
    r"(?i)^=*\s*\d+(?:/\d+)?\s+tests?\s+collected(?:\s*\([^)]*\))?(?:,\s*\d+\s+warnings?)*(?:\s+in\s+[\d.]+s)?\s*=*$"
)
_FINAL_COLLECT_ONLY_LINE_RE = re.compile(
    r"(?i)^=*\s*(?:\d+(?:/\d+)?\s+tests?\s+collected(?:\s*\([^)]*\))?(?:,\s*\d+\s+warnings?)*(?:\s+in\s+[\d.]+s)?|collected\s+\d+\s+items?(?:\s*/\s*\d+\s+(?:deselected|selected))*(?:,\s*\d+\s+warnings?)*(?:\s+in\s+[\d.]+s)?)\s*=*$"
)
_PYTEST_QQ_COLLECT_COUNT_LINE_RE = re.compile(r"^[^\s:]+\.py:\s*\d+$")
_FINAL_SKIPPED_ONLY_LINE_RE = re.compile(
    r"(?i)^=*\s*(?:\d+\s+(?:skipped|deselected|xfailed|warnings?)(?:\s*,\s*)?)+(?:\s+in\s+[\d.]+s(?:\s*\([^)]*\))?)?\s*=*$"
)
_ZERO_PASSED_PYTEST_SUMMARY_RE = re.compile(
    r"(?i)^=*\s*(?:\d+\s+(?:skipped|deselected|xfailed|warnings?)\s*,\s*)*0\s+passed(?:\s*,\s*\d+\s+(?:skipped|deselected|xfailed|warnings?))*(?:\s+in\s+[\d.]+s(?:\s*\([^)]*\))?)?\s*=*$"
)
_UNITTEST_RAN_RE = re.compile(r"(?i)^ran\s+(\d+)\s+tests?\b")
_UNITTEST_OK_SKIPPED_RE = re.compile(r"(?i)^ok\s*\(\s*skipped\s*=\s*(\d+)\s*\)$")
_UNITTEST_SEP_RE = re.compile(r"^-{5,}$")
_UNITTEST_PROGRESS_LINE_RE = re.compile(r"^[.suFxXE]+$")
_UNITTEST_VERBOSE_PASS_LINE_RE = re.compile(
    r"(?i)^[A-Za-z_]\w*\s+\([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\)\s+\.\.\.\s+(?:ok|expected failure|unexpected success)\s*$"
)
_UNITTEST_VERBOSE_HEADER_RE = re.compile(
    r"^[A-Za-z_]\w*\s+\([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\)$"
)
_UNITTEST_VERBOSE_DOC_PASS_RE = re.compile(
    r"(?i)^.+\s+\.\.\.\s+(?:ok|expected failure|unexpected success)\s*$"
)
_UNITTEST_VERBOSE_SKIP_LINE_RE = re.compile(
    r"(?i)^[A-Za-z_]\w*\s+\([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\)\s+\.\.\.\s+skipped\b"
)
_UNITTEST_SUBTEST_SKIP_RE = re.compile(
    r"(?i)^[A-Za-z_]\w*\s+\([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\)\s+\(.+\)\s+\.\.\.\s+skipped\b"
)
_UNITTEST_SUBTEST_HEADER_RE = re.compile(
    r"^[A-Za-z_]\w*\s+\([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\)\s+\(.+\)$"
)
_UNITTEST_VERBOSE_DOC_SKIP_RE = re.compile(r"(?i)^.+\s+\.\.\.\s+skipped\b")
_UNITTEST_BARE_OUTCOME_RE = re.compile(
    r"(?i)^(?:ok|skipped\b.*|expected failure|unexpected success|fail|error)$"
)
_CARGO_ZERO_PASSED_RE = re.compile(
    r"(?i)^test result:\s*ok\.\s*0\s+passed;\s*0\s+failed;\s*\d+\s+ignored\b"
)
_VITEST_SKIPPED_ONLY_RE = re.compile(r"(?i)^tests\s+\d+\s+skipped\s*\(\d+\)$")
_JEST_SKIPPED_ONLY_RE = re.compile(
    r"(?i)^tests:\s+(?:\d+\s+(?:skipped|todo|pending),\s*)+\d+\s+total$"
)
_MOCHA_ZERO_PASSING_RE = re.compile(r"(?i)^0\s+passing(?:\s*\([^)]+\))?$")
_FAILED_PYTEST_SUMMARY_LINE_RE = re.compile(
    r"(?i)^=*\s*(?:\d+\s+[a-z][a-z ]*,\s*)*[1-9]\d*\s+(?:failed|errors?)(?:\s*,\s*\d+\s+[a-z][a-z ]*)*(?:\s+in\s+[\d.]+s(?:\s*\([^)]*\))?)?\s*=*$"
)
_FAILED_CARGO_SUMMARY_LINE_RE = re.compile(r"(?i)^test result:\s*failed\.")
_POSITIVE_PYTEST_SUMMARY_LINE_RE = re.compile(
    r"(?i)^=*\s*(?:\d+\s+[a-z][a-z ]*,\s*)*[1-9]\d*\s+(?:passed|failed|errors?|xpassed)(?:\s*,\s*\d+\s+[a-z][a-z ]*)*(?:\s+in\s+[\d.]+s(?:\s*\([^)]*\))?)?\s*=*$"
)
_POSITIVE_OTHER_SUMMARY_LINE_RE = re.compile(
    r"(?i)^(?:ran\s+[1-9]\d*\s+tests?(?:\s+in\s+[\d.]+s)?|test result:\s*ok\.\s*[1-9]\d*\s+passed\b.*|[1-9]\d*\s+passing(?:\s*\([^)]+\))?|tests?:?\s+(?:\d+\s+[a-z]+,\s*)*[1-9]\d*\s+passed\b.*)$"
)
_PYTEST_PROGRESS_LINE_RE = re.compile(
    r"^(?P<syms>[.suFxXE]+)(?:\s+\[\s*(?:\d+%|\d+/\d+)\s*\])?(?:\s+[\d.]+(?:ns|us|\u00b5s|ms|s|m))?$"
)
_PYTEST_MARKED_PROGRESS_LINE_RE = re.compile(
    r"^(?P<syms>[.suFxXE]+)\s+\[\s*(?P<cur>\d+)(?:(?P<pct>%)|/(?P<tot>\d+))\s*\](?:\s+[\d.]+(?:ns|us|\u00b5s|ms|s|m))?$"
)
_PYTEST_SECTION_HEADER_RE = re.compile(
    r"(?i)^=+\s*(?:short test summary info|warnings summary|slowest\s+\d*\s*durations|slowest durations|failures|errors|passes)\s*=+$"
)


def _unittest_verbose_has_real_pass(
    body_lines: Sequence[str],
    ut_ran: int,
    ut_skipped: int,
) -> bool:
    skipped_subtests = 0
    skipped_methods = 0
    passed_methods = 0
    for idx, ln in enumerate(body_lines):
        next_is_bare_outcome = (idx + 1 < len(body_lines)) and bool(
            _UNITTEST_BARE_OUTCOME_RE.match(body_lines[idx + 1])
        )
        if _UNITTEST_SUBTEST_SKIP_RE.match(ln) or (
            idx > 0
            and _UNITTEST_SUBTEST_HEADER_RE.match(body_lines[idx - 1])
            and _UNITTEST_VERBOSE_DOC_SKIP_RE.match(ln)
        ):
            skipped_subtests += 1
        elif _UNITTEST_VERBOSE_SKIP_LINE_RE.match(ln) or (
            idx > 0
            and _UNITTEST_VERBOSE_HEADER_RE.match(body_lines[idx - 1])
            and _UNITTEST_VERBOSE_DOC_SKIP_RE.match(ln)
        ):
            skipped_methods += 1
        elif _UNITTEST_VERBOSE_PASS_LINE_RE.match(ln):
            if not next_is_bare_outcome:
                passed_methods += 1
            elif body_lines[idx + 1].lower().startswith("skipped"):
                skipped_methods += 1
        elif (
            idx > 0
            and _UNITTEST_VERBOSE_HEADER_RE.match(body_lines[idx - 1])
            and _UNITTEST_VERBOSE_DOC_PASS_RE.match(ln)
        ):
            if not next_is_bare_outcome:
                passed_methods += 1
            elif body_lines[idx + 1].lower().startswith("skipped"):
                skipped_methods += 1
    return (
        passed_methods >= 1
        and skipped_subtests > 0
        and (ut_skipped - skipped_subtests) < ut_ran
        and skipped_methods < ut_ran
    )


def _stream_has_pytest_executed_progress(s_lines: Sequence[str]) -> bool:
    if not s_lines:
        return False
    hdr_idx: int | None = None
    for idx, ln in enumerate(s_lines):
        if _PYTEST_SECTION_HEADER_RE.match(ln):
            hdr_idx = idx
            break
    if hdr_idx is not None:
        end_idx = hdr_idx - 1
    elif (
        _FINAL_SKIPPED_ONLY_LINE_RE.match(s_lines[-1])
        or _ZERO_PASSED_PYTEST_SUMMARY_RE.match(s_lines[-1])
    ):
        end_idx = len(s_lines) - 2
    else:
        end_idx = len(s_lines) - 1
    if end_idx < 0:
        return False

    m_end = _PYTEST_MARKED_PROGRESS_LINE_RE.match(s_lines[end_idx])
    if m_end is None:
        return bool(
            (m := _PYTEST_PROGRESS_LINE_RE.match(s_lines[end_idx]))
            and any(ch in ".uFXE" for ch in m.group("syms"))
        )

    mode = "pct" if m_end.group("pct") else "cnt"
    end_cur = int(m_end.group("cur"))
    end_tot = int(m_end.group("tot")) if m_end.group("tot") else None

    rev_block: list[tuple[str, int]] = [(m_end.group("syms"), end_cur)]
    prev_cur = end_cur
    idx = end_idx - 1
    while idx >= 0:
        m = _PYTEST_MARKED_PROGRESS_LINE_RE.match(s_lines[idx])
        if m is None:
            break
        row_mode = "pct" if m.group("pct") else "cnt"
        if row_mode != mode:
            break
        row_cur = int(m.group("cur"))
        if mode == "cnt":
            row_tot = int(m.group("tot"))
            if row_tot != end_tot:
                break
        if row_cur >= prev_cur:
            break
        rev_block.append((m.group("syms"), row_cur))
        prev_cur = row_cur
        idx -= 1

    block = list(reversed(rev_block))
    chosen_block: list[tuple[str, int]] = [block[-1]]

    if mode == "cnt" and end_tot is not None:
        for start in range(len(block)):
            cand = block[start:]
            running = 0
            ok = True
            for syms, cur in cand:
                running += len(syms)
                if running != cur:
                    ok = False
                    break
            if ok and running == end_tot:
                chosen_block = cand
                break
    elif mode == "pct" and end_cur == 100:
        for start in range(len(block)):
            cand = block[start:]
            total = sum(len(syms) for syms, _ in cand)
            if total <= 0:
                continue
            running = 0
            ok = True
            for syms, cur in cand:
                running += len(syms)
                if abs((100 * running) // total - cur) > 1:
                    ok = False
                    break
            if ok:
                chosen_block = cand
                break

    return any(ch in ".uFXE" for syms, _ in chosen_block for ch in syms)


def _is_positive_summary_line(line: str) -> bool:
    return bool(
        _POSITIVE_PYTEST_SUMMARY_LINE_RE.match(line)
        or _POSITIVE_OTHER_SUMMARY_LINE_RE.match(line)
    )


def _has_failed_tests_output(text: str) -> bool:
    clean_text = _ANSI_ESCAPE_RE.sub("", text)
    for raw_ln in clean_text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if _FAILED_PYTEST_SUMMARY_LINE_RE.match(ln) or _FAILED_CARGO_SUMMARY_LINE_RE.match(ln):
            return True
    return False


def _has_zero_tests_output(
    text: str,
    *,
    is_pytest: bool = False,
    streams: Sequence[str] | None = None,
    pytest_streams: Sequence[str] | None = None,
) -> bool:
    clean_text = _ANSI_ESCAPE_RE.sub("", text)
    if _ZERO_TESTS_OUTPUT_RE.search(clean_text):
        return True
    lines = [ln.strip() for ln in clean_text.splitlines() if ln.strip()]
    if not lines:
        return bool(clean_text.strip())

    # Check each non-empty stream independently for collect-only summary lines
    # (on its last line AND anywhere as a standalone line).
    stream_lines_list: list[list[str]] = []
    for raw_stream in (streams if streams is not None else (text,)):
        if not raw_stream:
            continue
        clean_s = _ANSI_ESCAPE_RE.sub("", raw_stream)
        s_lines = [ln.strip() for ln in clean_s.splitlines() if ln.strip()]
        if not s_lines:
            continue
        stream_lines_list.append(s_lines)
        if _FINAL_COLLECT_ONLY_LINE_RE.match(s_lines[-1]) or any(
            _COLLECT_ONLY_TESTS_LINE_RE.match(ln) for ln in s_lines
        ):
            return True

    # Unittest all-skipped: attribute Ran/OK/progress strictly per-stream.
    for s_lines in stream_lines_list:
        ran_idx: int | None = None
        ut_ran: int | None = None
        for idx, ln in enumerate(s_lines):
            m_ran = _UNITTEST_RAN_RE.match(ln)
            if m_ran:
                ran_idx = idx
                ut_ran = int(m_ran.group(1))
        if ran_idx is None or ut_ran is None or ut_ran <= 0:
            continue
        ut_skipped: int | None = None
        for ln in s_lines[ran_idx + 1:]:
            m_skip = _UNITTEST_OK_SKIPPED_RE.match(ln)
            if m_skip:
                ut_skipped = int(m_skip.group(1))
        if ut_skipped is None or ut_skipped < ut_ran:
            continue
        sep_idx = ran_idx - 1 if (ran_idx > 0 and _UNITTEST_SEP_RE.match(s_lines[ran_idx - 1])) else ran_idx
        body_lines = s_lines[:sep_idx]
        if body_lines and _UNITTEST_PROGRESS_LINE_RE.match(body_lines[-1]):
            has_ut_pass_indicator = any(ch in ".u" for ch in body_lines[-1])
        else:
            has_ut_pass_indicator = _unittest_verbose_has_real_pass(
                body_lines, ut_ran, ut_skipped
            )
        if not has_ut_pass_indicator:
            return True

    has_positive_pytest_summary = any(_POSITIVE_PYTEST_SUMMARY_LINE_RE.match(ln) for ln in lines)
    has_positive_summary = has_positive_pytest_summary or any(
        _POSITIVE_OTHER_SUMMARY_LINE_RE.match(ln) for ln in lines
    )

    if is_pytest and not has_positive_pytest_summary:
        if _PYTEST_QQ_COLLECT_COUNT_LINE_RE.match(lines[-1]) or any(
            _PYTEST_QQ_COLLECT_COUNT_LINE_RE.match(s_lines[-1]) for s_lines in stream_lines_list
        ):
            return True

    pytest_stream_lines_list: list[list[str]] = []
    raw_pytest_streams = (
        pytest_streams
        if pytest_streams is not None
        else (streams if streams is not None else (text,))
    )
    for raw_stream in raw_pytest_streams:
        if not raw_stream:
            continue
        clean_s = _ANSI_ESCAPE_RE.sub("", raw_stream)
        s_lines = [ln.strip() for ln in clean_s.splitlines() if ln.strip()]
        if s_lines:
            pytest_stream_lines_list.append(s_lines)

    has_executed_progress = False
    if is_pytest and not has_positive_summary:
        has_executed_progress = any(
            _stream_has_pytest_executed_progress(s_lines)
            for s_lines in pytest_stream_lines_list
        )

    if "[notrun]" in clean_text.lower() and not has_positive_summary and not has_executed_progress:
        return True

    if not has_positive_summary:
        if _FINAL_SKIPPED_ONLY_LINE_RE.match(lines[-1]):
            return True
        for ln in lines:
            if (
                _ZERO_PASSED_PYTEST_SUMMARY_RE.match(ln)
                or _CARGO_ZERO_PASSED_RE.match(ln)
                or _VITEST_SKIPPED_ONLY_RE.match(ln)
                or _JEST_SKIPPED_ONLY_RE.match(ln)
                or _MOCHA_ZERO_PASSING_RE.match(ln)
            ):
                return True

    if _COLLECTION_OR_DESELECTED_RE.search(clean_text) and not has_positive_summary:
        return True

    if is_pytest and not has_positive_summary and not has_executed_progress:
        return True
    return False
_INFO_ONLY_SUBCOMMANDS: frozenset[str] = frozenset({"help", "version", "rule", "linter", "info"})
_VERSION_SHORT_V_EXES: frozenset[str] = frozenset(
    {"node", "npm", "pnpm", "yarn", "tsc", "eslint", "deno", "bun", "docker", "podman"}
)
_LEGACY_ARTIFACT_CHECK_KINDS: frozenset[str] = frozenset(
    {"readback_confirmed", "conclusion_present", "citations_present"}
)


def normalize_evidence_level(raw: Any) -> str:
    """Normalize an evidence level string to uppercase L0-L4 or raise ValueError."""
    if not isinstance(raw, str):
        raise ValueError(f"invalid_evidence_level: expected str, got {type(raw).__name__}")
    norm = raw.strip().upper()
    if norm not in _LEVEL_RANK:
        raise ValueError(f"invalid_evidence_level: {raw!r} not in {EVIDENCE_LEVELS}")
    return norm


def format_evidence_badge(level: str) -> str:
    """Return concise Chinese badge label for a validated evidence level."""
    norm = normalize_evidence_level(level)
    return _BADGE_LABELS[norm]


def _exe_stem(raw_tok: str) -> str:
    tok = raw_tok.strip().replace("\\", "/")
    base = tok.rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if base.endswith(ext):
            base = base[: -len(ext)]
            break
    return base


def _classify_name_only(check_name: str) -> str:
    clean = check_name.strip() if isinstance(check_name, str) else ""
    if not clean:
        return ""
    if _NAME_L3_RE.search(clean):
        return "L3"
    if _NAME_L2_RE.search(clean):
        return "L2"
    if _NAME_L1_RE.search(clean):
        return "L1"
    return ""


def _validate_argv(argv: Any) -> list[str] | None:
    """Return stripped argv token list iff argv is a non-empty list/tuple of non-empty strings."""
    if not isinstance(argv, (list, tuple)) or len(argv) == 0:
        return None
    out: list[str] = []
    for tok in argv:
        if not isinstance(tok, str):
            return None
        clean = tok.strip()
        if not clean:
            return None
        out.append(clean)
    return out


def _token_is_info_flag(tok: str) -> bool:
    tok_low = tok.lower()
    return (
        tok in _INFO_ONLY_FLAGS
        or tok_low in _INFO_ONLY_FLAGS
        or any(tok_low.startswith(prefix) for prefix in _INFO_ONLY_FLAG_PREFIXES)
    )


def _addopts_has_info_flag(opt_val: str) -> bool:
    cleaned = opt_val.strip().lstrip("=").strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        cleaned = cleaned[1:-1].strip()
    if not cleaned.lower().startswith("addopts="):
        return False
    raw_val = cleaned.split("=", 1)[1].strip()
    if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ("'", '"'):
        raw_val = raw_val[1:-1].strip()
    try:
        sub_toks = shlex.split(raw_val, posix=True)
    except ValueError:
        sub_toks = raw_val.split()
    return any(_token_is_info_flag(sub_tok.strip("'\"")) for sub_tok in sub_toks)


def _is_pytest_argv(argv: Sequence[Any] | None) -> bool:
    tokens = _validate_argv(argv)
    if tokens is None:
        return False
    exe = _exe_stem(tokens[0])
    rest = tokens[1:]
    if exe in ("uv", "poetry") and rest and rest[0].lower() == "run":
        sub = rest[1:]
        while sub and sub[0].startswith("-"):
            sub = sub[1:]
        return _is_pytest_argv(sub)
    if exe in ("npx", "uvx"):
        sub = list(rest)
        while sub and sub[0].startswith("-"):
            sub = sub[1:]
        return _is_pytest_argv(sub)
    if exe in ("npm", "pnpm", "yarn") and rest:
        subcmd = rest[0].lower()
        if subcmd in ("exec", "dlx"):
            sub = rest[1:]
            while sub and sub[0].startswith("-"):
                sub = sub[1:]
            return _is_pytest_argv(sub)
        if subcmd == "run" and len(rest) >= 2:
            return bool(_NAME_PYTEST_RE.search(rest[1].strip()))
        return False
    if exe == "pytest":
        return True
    if _PYTHON_EXE_RE.match(exe):
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok == "-m" and idx + 1 < len(rest):
                return rest[idx + 1].strip().lower().split(".", 1)[0] == "pytest"
            if tok in ("-c", "-"):
                return False
            if tok.startswith("-"):
                idx += 2 if (tok in ("-W", "-X") and idx + 1 < len(rest)) else 1
                continue
            break
    return False


def _is_pytest_check(check_name: str, argv: Sequence[Any] | None) -> bool:
    if argv is not None:
        return _is_pytest_argv(argv)
    return bool(isinstance(check_name, str) and _NAME_PYTEST_RE.search(check_name.strip()))


def _is_non_executing_info_argv(exe: str, rest: Sequence[str]) -> bool:
    """Return True if argv only queries version/help info rather than executing a real check."""
    args_before_dd: list[str] = []
    for tok in rest:
        if tok == "--":
            break
        args_before_dd.append(tok)

    first_pos = ""
    i = 0
    while i < len(args_before_dd):
        tok = args_before_dd[i]
        tok_low = tok.lower()
        if _token_is_info_flag(tok):
            return True
        if tok_low in ("-o", "--override-ini") and i + 1 < len(args_before_dd):
            if _addopts_has_info_flag(args_before_dd[i + 1]):
                return True
            i += 2
            continue
        if tok_low.startswith("-o") and len(tok) > 2:
            if _addopts_has_info_flag(tok[2:]):
                return True
        if tok_low.startswith("--override-ini="):
            if _addopts_has_info_flag(tok.split("=", 1)[1]):
                return True
        if tok == "-v" and exe in _VERSION_SHORT_V_EXES:
            return True
        if not first_pos and not tok.startswith("-"):
            first_pos = tok_low
        i += 1

    if first_pos in _INFO_ONLY_SUBCOMMANDS:
        return True

    # Bare `ruff` (no subcommand or target path) does not execute a lint check.
    if exe == "ruff" and not first_pos:
        return True

    return False


def _is_python_script_argv(tokens: Sequence[str]) -> bool:
    """Return True iff tokens invoke a Python interpreter with a script path (not -c/-m/info)."""
    if not tokens:
        return False
    exe = _exe_stem(tokens[0])
    if not _PYTHON_EXE_RE.match(exe):
        return False
    rest = tokens[1:]
    if _is_non_executing_info_argv(exe, rest):
        return False
    idx = 0
    while idx < len(rest):
        tok = rest[idx]
        if tok in ("-m", "-c", "-"):
            return False
        if tok.startswith("-"):
            if tok in ("-W", "-X") and idx + 1 < len(rest):
                idx += 2
            else:
                idx += 1
            continue
        return True
    return False


def _classify_argv_command(argv: Sequence[Any] | None) -> str:
    """Classify strictly from executable and subcommand/module tokens, never file paths or -k args."""
    tokens = _validate_argv(argv)
    if tokens is None:
        return ""

    exe = _exe_stem(tokens[0])
    rest = tokens[1:]
    if _is_non_executing_info_argv(exe, rest):
        return ""

    # Unwrap common runners (uv run ..., poetry run ..., npx ..., pnpm/yarn exec/dlx ...)
    if exe in ("uv", "poetry") and rest and rest[0].lower() == "run":
        sub = rest[1:]
        while sub and sub[0].startswith("-"):
            sub = sub[1:]
        return _classify_argv_command(sub)
    if exe in ("npx", "uvx"):
        sub = list(rest)
        while sub and sub[0].startswith("-"):
            sub = sub[1:]
        return _classify_argv_command(sub)
    if exe in ("npm", "pnpm", "yarn") and rest:
        subcmd = rest[0].lower()
        if subcmd in ("test", "t"):
            return "L2"
        if subcmd in ("exec", "dlx"):
            sub = rest[1:]
            while sub and sub[0].startswith("-"):
                sub = sub[1:]
            return _classify_argv_command(sub)
        if subcmd == "run" and len(rest) >= 2:
            return _classify_name_only(rest[1])
        return ""

    if exe in _L3_EXES:
        return "L3"
    if exe in _L2_EXES:
        return "L2"
    if exe in _L1_EXES:
        return "L1"

    if exe == "cargo" and rest:
        subcmd = next((t.lower() for t in rest if not t.startswith("-")), "")
        if subcmd == "test":
            return "L2"
        if subcmd in ("check", "clippy"):
            return "L1"
        return ""

    if exe == "go" and rest:
        subcmd = next((t.lower() for t in rest if not t.startswith("-")), "")
        if subcmd == "test":
            return "L2"
        if subcmd == "vet":
            return "L1"
        return ""

    if exe == "node":
        for i, tok in enumerate(rest):
            if tok in ("--check", "-c"):
                # Require at least one target file argument after --check / -c.
                return "L1" if any(t.strip() and not t.startswith("-") for t in rest[i + 1 :]) else ""
            if not tok.startswith("-"):
                break
        return ""

    if _PYTHON_EXE_RE.match(exe):
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok == "-m" and idx + 1 < len(rest):
                mod = rest[idx + 1].strip().lower().split(".", 1)[0]
                mod_rest = rest[idx + 2 :]
                if _is_non_executing_info_argv(mod, mod_rest):
                    return ""
                if mod == "py_compile" and not any(t.strip() and not t.startswith("-") for t in mod_rest):
                    return ""
                if mod in _L3_EXES:
                    return "L3"
                if mod in _L2_EXES:
                    return "L2"
                if mod in _L1_EXES:
                    return "L1"
                return ""
            if tok in ("-c", "-"):
                return ""
            if tok.startswith("-"):
                # Skip interpreter flags that take an argument (e.g. -W, -X)
                if tok in ("-W", "-X") and idx + 1 < len(rest):
                    idx += 2
                else:
                    idx += 1
                continue
            # First positional arg is a script path: do not infer level from file paths.
            break
        return ""

    return ""


def classify_check_level(
    check_name: str,
    argv: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Classify a verification check into L1/L2/L3 from check name and executable/subcommand only.

    When `argv` is explicitly provided, it MUST be a well-formed executed check command
    (not a version/help probe, unknown executable, or malformed argv) to promote to L1/L2.
    Returns 'L0' (fail-closed unknown) when neither command nor check name identifies a known tier.
    """
    if argv is not None:
        tokens = _validate_argv(argv)
        if tokens is None:
            return "L0"
        cmd_level = _classify_argv_command(tokens)
        if cmd_level:
            return cmd_level
        if _is_python_script_argv(tokens) and _classify_name_only(check_name) == "L3":
            return "L3"
        return "L0"
    name_level = _classify_name_only(check_name)
    if name_level:
        return name_level
    return "L0"


def _parse_check_record(raw: Any, idx: int) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {
            "name": f"check-{idx}",
            "level": "L0",
            "passed": False,
            "reason": f"invalid_check_record:{type(raw).__name__}",
        }
    raw_name = raw.get("name") if raw.get("name") is not None else raw.get("checkName")
    clean_name = str(raw_name).strip() if isinstance(raw_name, str) else ""
    display_name = clean_name or f"check-{idx}"
    has_argv = "argv" in raw and raw["argv"] is not None
    raw_argv = raw.get("argv") if has_argv else None

    raw_kind = raw.get("kind")
    clean_kind = str(raw_kind).strip().lower() if isinstance(raw_kind, str) else ""
    if clean_kind in _LEGACY_ARTIFACT_CHECK_KINDS or (
        "kind" in raw and not clean_name and not has_argv
    ):
        legacy_name = (
            str(raw_kind).strip()
            if isinstance(raw_kind, str) and str(raw_kind).strip()
            else display_name
        )
        return {
            "name": legacy_name,
            "level": "L0",
            "passed": False,
            "reason": "legacy_artifact_acceptance_check_not_code_evidence",
        }

    auto_level = classify_check_level(clean_name, raw_argv)  # type: ignore[arg-type]
    level = auto_level
    invalid_level_reason = ""
    if "level" in raw and raw["level"] is not None:
        exp_raw = raw["level"]
        if isinstance(exp_raw, str) and exp_raw.strip().upper() in _VALID_CHECK_LEVELS:
            exp_lvl = exp_raw.strip().upper()
            # Never trust self-reported level to elevate auto-classified level.
            if _LEVEL_RANK[exp_lvl] < _LEVEL_RANK[auto_level]:
                level = exp_lvl
        else:
            invalid_level_reason = f"invalid_explicit_level:{exp_raw!r}"

    verdicts: list[bool] = []
    if "passed" in raw:
        verdicts.append(raw["passed"] is True)
    if "ok" in raw:
        verdicts.append(raw["ok"] is True)
    if "exitCode" in raw:
        v = raw["exitCode"]
        verdicts.append(type(v) is int and v == 0)
    if "exit_code" in raw:
        v = raw["exit_code"]
        verdicts.append(type(v) is int and v == 0)
    passed = bool(verdicts) and all(verdicts)

    reason = ""
    if invalid_level_reason:
        passed = False
        reason = invalid_level_reason
    elif level == "L0":
        passed = False
        reason = "unknown_check_level"
    elif level == "L2":
        zero_executed = False
        failed_in_output = False
        has_explicit_positive_count = False
        for count_key in _ZERO_TESTS_COUNT_KEYS:
            if count_key in raw and raw[count_key] is not None:
                count_val = raw[count_key]
                if type(count_val) is int and count_val > 0:
                    has_explicit_positive_count = True
                else:
                    zero_executed = True
                    break
        if not zero_executed:
            output_vals: list[str] = []
            has_output_field = False
            for out_key in ("stdout", "stderr", "output", "outputPreview"):
                out_val = raw.get(out_key)
                if isinstance(out_val, str):
                    has_output_field = True
                    if out_val:
                        output_vals.append(out_val)
            combined_out = "\n".join(output_vals)
            combined_clean = _ANSI_ESCAPE_RE.sub("", combined_out)
            if combined_clean.strip():
                raw_stdout = raw.get("stdout")
                pytest_streams = (
                    [raw_stdout]
                    if isinstance(raw_stdout, str) and raw_stdout.strip()
                    else output_vals
                )
                if _has_failed_tests_output(combined_out):
                    failed_in_output = True
                elif _has_zero_tests_output(
                    combined_out,
                    is_pytest=_is_pytest_check(clean_name, raw_argv),
                    streams=output_vals,
                    pytest_streams=pytest_streams,
                ):
                    zero_executed = True
            elif has_output_field and not has_explicit_positive_count:
                zero_executed = True
        if failed_in_output:
            passed = False
            reason = "failed_tests_in_output"
        elif zero_executed:
            passed = False
            reason = "zero_tests_executed"

    out: dict[str, Any] = {
        "name": display_name,
        "level": level,
        "passed": passed,
    }
    if reason:
        out["reason"] = reason
    return out


def evaluate_evidence_ladder(
    *,
    checks: Iterable[Mapping[str, Any]] | None = None,
    isolated_verified: bool = False,
    live_smoke_passed: bool = False,
    adversarial_approved: bool = False,
    human_approved: bool = False,
) -> dict[str, Any]:
    """Evaluate fail-closed L0-L4 evidence ladder from checks and higher-level attestations."""
    if checks is not None and (
        isinstance(checks, (str, bytes, bytearray, Mapping)) or not isinstance(checks, Iterable)
    ):
        tiers = {"L1": False, "L2": False, "L3": False, "L4": False}
        blocker = f"checks 参数类型非法（需为检查记录序列，收到 {type(checks).__name__}）"
        return {
            "level": "L0",
            "badge": format_evidence_badge("L0"),
            "tiers": tiers,
            "failedChecks": [],
            "blockers": [blocker],
            "details": {
                "tiers": dict(tiers),
                "failedChecks": [],
            },
        }

    passed_by_level: dict[str, list[str]] = {"L0": [], "L1": [], "L2": [], "L3": []}
    failed_by_level: dict[str, list[str]] = {"L0": [], "L1": [], "L2": [], "L3": []}
    failed_checks: list[dict[str, Any]] = []
    extra_blockers: list[str] = []

    if checks is not None:
        for idx, item in enumerate(checks, start=1):
            rec = _parse_check_record(item, idx)
            lvl = rec["level"]
            if rec["passed"]:
                passed_by_level[lvl].append(rec["name"])
            else:
                failed_by_level[lvl].append(rec["name"])
                failed_checks.append(rec)
                if rec.get("reason", "").startswith("invalid_explicit_level:"):
                    extra_blockers.append(
                        f"检查 {rec['name']} 显式 level 非法 ({rec['reason']})"
                    )

    l0_failed = bool(failed_by_level["L0"])
    l1_failed = bool(failed_by_level["L1"])
    l2_failed = bool(failed_by_level["L2"])
    l3_failed = bool(failed_by_level["L3"])

    blockers: list[str] = []
    if l0_failed:
        blockers.append(f"存在未识别或非法检查记录: {', '.join(failed_by_level['L0'])}")
    if l1_failed:
        blockers.append(f"L1 静态/编译检查未通过: {', '.join(failed_by_level['L1'])}")
    if l2_failed:
        blockers.append(f"L2 自动化测试未通过: {', '.join(failed_by_level['L2'])}")
    if l3_failed:
        blockers.append(f"L3 隔离/实机验证未通过: {', '.join(failed_by_level['L3'])}")
    for msg in extra_blockers:
        if msg not in blockers:
            blockers.append(msg)

    # Strict fail-closed continuous ladder:
    # - L1 requires passed L1 evidence and no L0/L1 failures (L2 alone cannot light up L1).
    # - L2 requires tier_l1 + passed L2 evidence and no L2 failures.
    # - L3 strictly depends on tier_l2 + real attestation (isolated_verified or live_smoke_passed)
    #   and no L3 failures (self-reported level or check names alone cannot elevate to L3).
    # - L4 requires tier_l3 + adversarial_approved or human_approved.
    tier_l1 = (not l0_failed) and (not l1_failed) and bool(passed_by_level["L1"])
    tier_l2 = tier_l1 and (not l2_failed) and bool(passed_by_level["L2"])
    tier_l3 = (
        tier_l2
        and (not l3_failed)
        and (isolated_verified is True or live_smoke_passed is True)
    )
    tier_l4 = tier_l3 and (adversarial_approved is True or human_approved is True)

    if bool(passed_by_level["L2"]) and not tier_l1 and not l1_failed and not l0_failed:
        blockers.append("缺少 L1 静态/编译证据，不可仅凭 L2 测试点亮 L1/L2")
    if (isolated_verified is True or live_smoke_passed is True) and not tier_l2:
        blockers.append("缺少已通过的 L1/L2 证据，不可跳升 L3")

    if tier_l4:
        achieved = "L4"
    elif tier_l3:
        achieved = "L3"
    elif tier_l2:
        achieved = "L2"
    elif tier_l1:
        achieved = "L1"
    else:
        achieved = "L0"

    tiers = {
        "L1": tier_l1,
        "L2": tier_l2,
        "L3": tier_l3,
        "L4": tier_l4,
    }
    return {
        "level": achieved,
        "badge": format_evidence_badge(achieved),
        "tiers": tiers,
        "failedChecks": failed_checks,
        "blockers": blockers,
        "details": {
            "tiers": dict(tiers),
            "failedChecks": list(failed_checks),
        },
    }


def check_evidence_gate(achieved_level: str, required_level: str) -> dict[str, Any]:
    """Compare achieved evidence level against required threshold (fail-closed on invalid levels)."""
    norm_a = normalize_evidence_level(achieved_level)
    norm_r = normalize_evidence_level(required_level)
    rank_a = _LEVEL_RANK[norm_a]
    rank_r = _LEVEL_RANK[norm_r]
    return {
        "passed": rank_a >= rank_r,
        "achieved": norm_a,
        "required": norm_r,
        "gap": max(0, rank_r - rank_a),
    }
