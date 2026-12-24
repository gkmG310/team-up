"""Read-Only Multi-End Adversarial Review Committee for Team Up v0.3.4.

Reuses v0.3.3's hardened read-only advisor execution chain:
- Only contract-verified, handle-bound read-only sandboxed roles (`codex`, `antigravity`).
- Every reviewer runs in its own throwaway isolated temp directory (`cwd = temp_dir`)
  with a read-only `review-brief.md`, NEVER inside the repository or worker worktrees.
- Committed card diffs (`baseCommit..commitSha`) pass through pre-read size gates
  (`<= 2 MiB`), sensitive-filename exclusions, document-aware secret redaction,
  and marker-reserved diff assembly so omitted files and omission reasons never vanish.
- Fail-closed verdict aggregation with v0.8.4 single-reviewer timeout degrade:
  any `blocker` finding, non-timeout error, invalid output, or 0 completed reviewers
  sets `blocksRelease = True`; a single-reviewer timeout degrades (`timeoutDegraded = True`,
  `blocksRelease = False`) only when another reviewer completes without blockers.
"""
from __future__ import annotations

import codecs
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from difflib import unified_diff
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
from typing import Any, Callable, Sequence

from trisession.dispatch_spec import normalize_exclusive_path
from trisession.headless_job import run_headless_process
from trisession.readable_diff import redact_secrets_only

from .advisor import (
    ADVISOR_PRIORITY_ORDER,
    _assemble_budgeted_diff_section,
    _attest_held_identity,
    _extract_json_object,
    _hold_verified_advisor_exe,
    _is_sensitive_filename,
    _redact_full_text_checked,
    _sanitize_text,
    build_advisor_argv,
    verify_advisor_cli_contract,
)
from .context_budget import extract_first_line_conclusion, format_bounded_payload, render_bounded_block
from .risk_review import assess_change_risk, select_heterogeneous_reviewers
from .runtime import _path_within_allowed, _run_git, _run_git_bytes, _strip_dot_slash, safe_remove_tree_no_follow
from .workers import HostCliInfo, _child_env, _is_terminal_worker_event, parse_worker_output

AUTO_REVIEW_MIN_CARDS = 2
AUTO_REVIEW_MIN_FILES = 3
AUTO_REVIEW_MIN_LINES = 150

_MAX_REVIEW_DIFF_CHARS = 14_000
_MAX_REVIEW_FINDINGS_PER_REVIEWER = 12
_MAX_BLOB_INSPECT_BYTES = 2 * 1024 * 1024
_MAX_DIFF_FILES_PER_CARD = 16
_DEFAULT_REVIEW_TIMEOUT_SEC = 180
_MIN_REVIEW_TIMEOUT_SEC = 15
_MAX_REVIEW_TIMEOUT_SEC = 600


def _configured_review_timeout_sec() -> int:
    """Return validated review timeout from TEAMUP_REVIEW_TIMEOUT_SEC clamped to [15, 600]."""
    raw = os.environ.get("TEAMUP_REVIEW_TIMEOUT_SEC")
    if raw is None or isinstance(raw, bool):
        return _DEFAULT_REVIEW_TIMEOUT_SEC
    text = str(raw).strip()
    if not text or text.lower() in ("true", "false"):
        return _DEFAULT_REVIEW_TIMEOUT_SEC
    try:
        val = int(text, 10)
    except ValueError:
        return _DEFAULT_REVIEW_TIMEOUT_SEC
    return max(_MIN_REVIEW_TIMEOUT_SEC, min(_MAX_REVIEW_TIMEOUT_SEC, val))


configured_review_timeout_sec = _configured_review_timeout_sec

_DEFAULT_REVIEW_COOLDOWN_SEC = 300
_MIN_REVIEW_COOLDOWN_SEC = 30
_MAX_REVIEW_COOLDOWN_SEC = 3600
_DEFAULT_REVIEW_COOLDOWN_THRESHOLD = 2
_MIN_REVIEW_COOLDOWN_THRESHOLD = 1
_MAX_REVIEW_COOLDOWN_THRESHOLD = 5

_REVIEWER_COOLDOWN_LOCK = threading.Lock()
_REVIEWER_COOLDOWN_UNTIL: dict[str, float] = {}
_REVIEWER_CONSECUTIVE_TIMEOUTS: dict[str, int] = {}


def _configured_review_cooldown_sec() -> int:
    """Return validated cooldown duration from TEAMUP_REVIEW_COOLDOWN_SEC clamped to [30, 3600]."""
    raw = os.environ.get("TEAMUP_REVIEW_COOLDOWN_SEC")
    if raw is None or isinstance(raw, bool):
        return _DEFAULT_REVIEW_COOLDOWN_SEC
    text = str(raw).strip()
    if not text or text.lower() in ("true", "false"):
        return _DEFAULT_REVIEW_COOLDOWN_SEC
    try:
        val = int(text, 10)
    except ValueError:
        return _DEFAULT_REVIEW_COOLDOWN_SEC
    return max(_MIN_REVIEW_COOLDOWN_SEC, min(_MAX_REVIEW_COOLDOWN_SEC, val))


def _configured_review_cooldown_threshold() -> int:
    """Return validated timeout threshold from TEAMUP_REVIEW_COOLDOWN_THRESHOLD clamped to [1, 5]."""
    raw = os.environ.get("TEAMUP_REVIEW_COOLDOWN_THRESHOLD")
    if raw is None or isinstance(raw, bool):
        return _DEFAULT_REVIEW_COOLDOWN_THRESHOLD
    text = str(raw).strip()
    if not text or text.lower() in ("true", "false"):
        return _DEFAULT_REVIEW_COOLDOWN_THRESHOLD
    try:
        val = int(text, 10)
    except ValueError:
        return _DEFAULT_REVIEW_COOLDOWN_THRESHOLD
    return max(_MIN_REVIEW_COOLDOWN_THRESHOLD, min(_MAX_REVIEW_COOLDOWN_THRESHOLD, val))


def record_reviewer_outcome(role: str, status: str, *, now: float | None = None) -> None:
    """Update per-role consecutive timeout counter and cooldown circuit-breaker."""
    norm_role = str(role or "").strip().lower()
    if not norm_role:
        return
    ts = time.monotonic() if now is None else float(now)
    norm_status = str(status or "").strip().lower()
    with _REVIEWER_COOLDOWN_LOCK:
        if norm_status == "timed_out":
            cnt = _REVIEWER_CONSECUTIVE_TIMEOUTS.get(norm_role, 0) + 1
            _REVIEWER_CONSECUTIVE_TIMEOUTS[norm_role] = cnt
            if cnt >= _configured_review_cooldown_threshold():
                _REVIEWER_COOLDOWN_UNTIL[norm_role] = ts + float(_configured_review_cooldown_sec())
        elif norm_status:
            # Any non-timeout finished outcome (completed, error, invalid_output, etc.) breaks the consecutive streak.
            _REVIEWER_CONSECUTIVE_TIMEOUTS[norm_role] = 0
            _REVIEWER_COOLDOWN_UNTIL.pop(norm_role, None)


def is_reviewer_in_cooldown(role: str, *, now: float | None = None) -> bool:
    """Return True iff *role* is currently within its timeout cooldown window."""
    norm_role = str(role or "").strip().lower()
    if not norm_role:
        return False
    ts = time.monotonic() if now is None else float(now)
    with _REVIEWER_COOLDOWN_LOCK:
        until = _REVIEWER_COOLDOWN_UNTIL.get(norm_role)
        if until is None:
            return False
        if ts >= until:
            _REVIEWER_COOLDOWN_UNTIL.pop(norm_role, None)
            return False
        return True


def get_reviewer_cooldown_snapshot(*, now: float | None = None) -> dict[str, dict[str, Any]]:
    """Return current per-role timeout count and cooldown status snapshot."""
    ts = time.monotonic() if now is None else float(now)
    with _REVIEWER_COOLDOWN_LOCK:
        for r, until in list(_REVIEWER_COOLDOWN_UNTIL.items()):
            if ts >= until:
                _REVIEWER_COOLDOWN_UNTIL.pop(r, None)
        roles = sorted(set(_REVIEWER_CONSECUTIVE_TIMEOUTS) | set(_REVIEWER_COOLDOWN_UNTIL))
        out: dict[str, dict[str, Any]] = {}
        for r in roles:
            until = _REVIEWER_COOLDOWN_UNTIL.get(r)
            in_cd = until is not None and ts < until
            out[r] = {
                "consecutiveTimeouts": _REVIEWER_CONSECUTIVE_TIMEOUTS.get(r, 0),
                "inCooldown": in_cd,
                "remainingSec": round(max(0.0, until - ts), 1) if (in_cd and until is not None) else 0.0,
            }
        return out


def reset_reviewer_cooldowns() -> None:
    """Clear all in-memory reviewer timeout counters and cooldown windows."""
    with _REVIEWER_COOLDOWN_LOCK:
        _REVIEWER_COOLDOWN_UNTIL.clear()
        _REVIEWER_CONSECUTIVE_TIMEOUTS.clear()

COMMITTEE_LENSES: tuple[tuple[str, str, str], ...] = (
    (
        "correctness",
        "正确性、边界条件与并发竞态",
        "重点审查逻辑错误、状态机漏网、边界/空输入/异常路径、并发竞态与隐蔽数据损坏；目标是在单测绿灯情况下找出真实缺陷。",
    ),
    (
        "security_regression",
        "安全边界、写域与回归风险",
        "重点审查安全漏洞、路径穿越/脱敏/权限边界、契约破坏与跨模块回归风险；目标是在合入前拦住真实隐患。",
    ),
)

SINGLE_ADVISOR_LENS: tuple[str, str, str] = (
    "comprehensive",
    "综合对抗审查（正确性、安全与回归）",
    "综合审查逻辑正确性、边界条件、并发安全、敏感信息/权限边界与既有契约回归风险。",
)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def compute_diff_fingerprint(detail: dict[str, Any] | None) -> str:
    """Compute a deterministic fingerprint bound to the run's base commit and committed card SHAs."""
    if not isinstance(detail, dict):
        return ""
    cards = detail.get("cards") if isinstance(detail.get("cards"), list) else []
    committed: list[list[Any]] = []
    for c in cards:
        if not isinstance(c, dict):
            continue
        sha = str(c.get("commitSha") or "").strip()
        if not sha:
            continue
        cid = str(c.get("cardId") or "").strip()
        paths = sorted(str(p) for p in (c.get("paths") or []) if str(p).strip())
        committed.append([cid, sha, paths])
    if not committed:
        return ""
    committed.sort(key=lambda item: item[0])
    payload = {
        "projectId": str(detail.get("projectId") or "").strip(),
        "baseCommit": str(detail.get("baseCommit") or "").strip(),
        "cards": committed,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _resolve_card_diff_base(repo_path: Path, base_commit: str, commit_sha: str) -> str:
    """Use `commit_sha^` when available so downstream DAG cards only inspect their own delta, never upstream cards."""
    if commit_sha:
        parent_proc = _run_git(repo_path, "rev-parse", "--verify", f"{commit_sha}^", check=False, timeout=5.0)
        if parent_proc.returncode == 0 and (parent_proc.stdout or "").strip():
            return parent_proc.stdout.strip()
    return base_commit or "HEAD"


def _card_numstat_metrics(repo_path: Path, base_commit: str, commit_sha: str) -> tuple[bool, int, int, list[str]]:
    """Return `(ok, file_count, total_lines, changed_paths)` from `git diff --numstat -z --no-renames`."""
    diff_base = _resolve_card_diff_base(repo_path, base_commit, commit_sha)
    proc = _run_git(
        repo_path, "-c", "core.quotepath=false", "diff", "--numstat", "-z", "--no-renames", f"{diff_base}..{commit_sha}",
        check=False, timeout=5.0,
    )
    if proc.returncode != 0:
        return False, 0, 0, []
    if not proc.stdout:
        return True, 0, 0, []
    files: list[str] = []
    total_lines = 0
    for entry in proc.stdout.split("\0"):
        if not entry:
            continue
        parts = entry.split("\t", 2)
        if len(parts) < 3:
            continue
        ins_s, del_s, rel = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if ins_s.isdigit():
            total_lines += int(ins_s)
        if del_s.isdigit():
            total_lines += int(del_s)
        clean = _strip_dot_slash(rel.replace("\\", "/")).strip()
        if clean:
            files.append(clean)
    return True, len(files), total_lines, files


def should_auto_review_turbo(
    detail: dict[str, Any],
    repo_path: Path | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Option A turbo gate: auto-review when totalCards >= 2 OR totalFiles >= 3 OR totalLines >= 150."""
    cards = detail.get("cards") if isinstance(detail.get("cards"), list) else []
    passed_cards = [c for c in cards if isinstance(c, dict) and c.get("status") == "passed" and c.get("commitSha")]
    total_cards = len(passed_cards)
    base_commit = str(detail.get("baseCommit") or "").strip()

    distinct_files: set[str] = set()
    unlisted_file_count = 0
    total_lines = 0
    numstat_failed = False
    for c in passed_cards:
        delivery = c.get("delivery") if isinstance(c.get("delivery"), dict) else {}
        ds = delivery.get("diffStats") if isinstance(delivery.get("diffStats"), dict) else {}
        raw_paths = delivery.get("changedPaths") or ds.get("changedPaths") or []
        c_paths = [str(p).strip() for p in raw_paths if str(p).strip()]
        has_stats = bool(c_paths) or any(k in ds for k in ("files", "insertions", "deletions"))
        if has_stats:
            if c_paths:
                for p in c_paths:
                    distinct_files.add(p.casefold())
            else:
                unlisted_file_count += int(ds.get("files") or 0)
            total_lines += int(ds.get("insertions") or 0) + int(ds.get("deletions") or 0)
        elif repo_path is not None and base_commit and c.get("commitSha"):
            ok_ns, f_cnt, l_cnt, ns_paths = _card_numstat_metrics(repo_path, base_commit, str(c["commitSha"]))
            if not ok_ns:
                numstat_failed = True
            else:
                if ns_paths:
                    for p in ns_paths:
                        distinct_files.add(p.casefold())
                else:
                    unlisted_file_count += f_cnt
                total_lines += l_cnt

    total_files = len(distinct_files) + unlisted_file_count
    reasons: list[str] = []
    if total_cards >= AUTO_REVIEW_MIN_CARDS:
        reasons.append(f"multi_card:{total_cards}")
    if total_files >= AUTO_REVIEW_MIN_FILES:
        reasons.append(f"files:{total_files}")
    if total_lines >= AUTO_REVIEW_MIN_LINES:
        reasons.append(f"lines:{total_lines}")
    if numstat_failed:
        reasons.append("numstat_unavailable")
    risk_res = assess_change_risk(list(distinct_files), card_count=total_cards)
    if risk_res.get("triggersReview") is True:
        for risk_reason in risk_res.get("reasons") or []:
            text = str(risk_reason or "").strip()
            if text and text not in reasons:
                reasons.append(text)
    return bool(reasons), {
        "totalCards": total_cards,
        "totalFiles": total_files,
        "totalLines": total_lines,
        "reasons": reasons,
        "riskAssessment": risk_res,
    }


def _parse_raw_diff_z(raw_stdout: str) -> list[tuple[str, str, str, str]]:
    """Parse `git diff --raw -z --no-renames` into `(old_mode, new_mode, status, rel_path)` tuples.

    Fails closed (`ValueError("review_diff_collection_failed")`) on malformed output.
    """
    if not raw_stdout:
        return []
    tokens = raw_stdout.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    entries: list[tuple[str, str, str, str]] = []
    idx = 0
    while idx < len(tokens):
        header = tokens[idx]
        if not header:
            idx += 1
            continue
        if not header.startswith(":"):
            raise ValueError("review_diff_collection_failed")
        parts = header[1:].split(" ")
        if len(parts) < 5:
            raise ValueError("review_diff_collection_failed")
        old_mode, new_mode = parts[0].strip(), parts[1].strip()
        status = parts[4].strip()
        if idx + 1 >= len(tokens):
            raise ValueError("review_diff_collection_failed")
        if status[:1] in ("R", "C"):
            # Defensive handling if a rename/copy entry ever appeared despite --no-renames
            if idx + 2 >= len(tokens):
                raise ValueError("review_diff_collection_failed")
            rel = _strip_dot_slash(tokens[idx + 2].replace("\\", "/")).strip()
            idx += 3
        else:
            rel = _strip_dot_slash(tokens[idx + 1].replace("\\", "/")).strip()
            idx += 2
        if rel:
            entries.append((old_mode, new_mode, status, rel))
    return entries


def _collect_commit_diff_for_card(
    repo_path: Path,
    *,
    base_commit: str,
    commit_sha: str,
    exclusive_paths: list[str] | None,
    budget: int,
    scrub_roots: tuple[Path, ...],
) -> tuple[str, list[str], list[str]]:
    """Collect redacted, size-gated committed diff for one card (`commit_sha^..commit_sha`).

    Returns `(diff_text, changed_allowed_files, out_of_scope_files)`.
    Fails closed (`ValueError("review_diff_collection_failed")`) if git diff or required blob reads fail.
    """
    diff_base = _resolve_card_diff_base(repo_path, base_commit, commit_sha)
    raw_proc = _run_git(
        repo_path, "-c", "core.quotepath=false", "diff", "--raw", "-z", "--no-renames", f"{diff_base}..{commit_sha}",
        check=False, timeout=5.0,
    )
    if raw_proc.returncode != 0:
        raise ValueError("review_diff_collection_failed")
    raw_entries = _parse_raw_diff_z(raw_proc.stdout or "")
    allowed_entries: list[tuple[str, str, str, str]] = []
    allowed_files: list[str] = []
    sensitive_allowed: list[str] = []
    out_of_scope: list[str] = []
    for old_mode, new_mode, status, rel in raw_entries:
        low = rel.casefold()
        if low == ".git" or low.startswith(".git/") or low == ".teamup" or low.startswith(".teamup/"):
            continue
        # Check write scope BEFORE sensitive-filename filtering so out-of-scope secret files still trigger scope_gate!
        if exclusive_paths is not None and not _path_within_allowed(rel, exclusive_paths):
            out_of_scope.append(rel)
            continue
        if _is_sensitive_filename(rel):
            sensitive_allowed.append(rel)
            continue
        allowed_entries.append((old_mode, new_mode, status, rel))
        allowed_files.append(rel)

    if not allowed_files and not sensitive_allowed and not out_of_scope:
        return "", [], []

    if budget <= 0:
        # Aggregate budget exhausted for this card: scope_gate and changed-file accounting still ran above.
        return "", allowed_files, out_of_scope

    previews: list[tuple[str, str]] = []
    markers: list[tuple[str, str]] = []
    for s_rel in sensitive_allowed:
        markers.append((s_rel, f"--- a/{s_rel}\n+++ b/{s_rel}\n# [omitted: sensitive filename]"))

    for old_mode, new_mode, _status, rel in allowed_entries[:_MAX_DIFF_FILES_PER_CARD]:
        if old_mode == "160000" or new_mode == "160000":
            markers.append((rel, f"--- a/{rel}\n+++ b/{rel}\n# [omitted: submodule/gitlink change]"))
            continue
        suffix = Path(rel).suffix.casefold()
        before_bytes = b""
        after_bytes = b""
        before_oversized = False
        after_oversized = False
        expect_before = old_mode != "000000"
        expect_after = new_mode != "000000"

        for rev, expect_side, is_after in ((diff_base, expect_before, False), (commit_sha, expect_after, True)):
            if not expect_side:
                continue
            sz = _run_git(repo_path, "cat-file", "-s", f"{rev}:{rel}", check=False, timeout=5.0)
            if sz.returncode != 0 or not (sz.stdout or "").strip().isdigit():
                raise ValueError("review_diff_collection_failed")
            blob_size = int(sz.stdout.strip())
            if blob_size > _MAX_BLOB_INSPECT_BYTES:
                if is_after:
                    after_oversized = True
                else:
                    before_oversized = True
            else:
                sh = _run_git_bytes(repo_path, "show", f"{rev}:{rel}", check=False, timeout=5.0)
                if sh.returncode != 0:
                    raise ValueError("review_diff_collection_failed")
                if is_after:
                    after_bytes = sh.stdout or b""
                else:
                    before_bytes = sh.stdout or b""

        if before_oversized or after_oversized:
            marker = f"--- a/{rel}\n+++ b/{rel}\n# [omitted: file exceeds {_MAX_BLOB_INSPECT_BYTES // 1024} KiB inspection limit; inspect locally]"
            markers.append((rel, marker))
            continue
        if b"\x00" in before_bytes[:4096] or b"\x00" in after_bytes[:4096]:
            markers.append((rel, f"--- a/{rel}\n+++ b/{rel}\n# [omitted: binary file]"))
            continue
        before_red, before_amb = _redact_full_text_checked(before_bytes.decode("utf-8", errors="replace"), suffix=suffix)
        after_red, after_amb = _redact_full_text_checked(after_bytes.decode("utf-8", errors="replace"), suffix=suffix)
        if before_amb or after_amb:
            omitted = f"--- a/{rel}\n+++ b/{rel}\n# [omitted: ambiguous redaction boundary]"
            markers.append((rel, omitted))
            continue
        patch_lines = list(
            unified_diff(
                before_red.splitlines(),
                after_red.splitlines(),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                n=3,
                lineterm="",
            )
        )
        if patch_lines:
            previews.append((rel, "\n".join(patch_lines)))
        else:
            note = f"--- a/{rel}\n+++ b/{rel}\n# [omitted: changed lines fully redacted or whitespace-only]"
            markers.append((rel, note))

    extra = allowed_files[_MAX_DIFF_FILES_PER_CARD:]
    diff_text = _assemble_budgeted_diff_section(
        previews,
        markers,
        extra,
        budget,
        scrub_roots=scrub_roots,
        section_kind="tracked",
    )
    return diff_text, allowed_files, out_of_scope


def build_review_brief(
    detail: dict[str, Any],
    repo_path: Path,
    *,
    max_diff_chars: int = _MAX_REVIEW_DIFF_CHARS,
) -> tuple[str, dict[str, Any]]:
    """Build bounded, secret-redacted, path-scrubbed review brief from committed task cards."""
    scrub_roots: tuple[Path, ...] = (repo_path,)
    base_commit = str(detail.get("baseCommit") or "").strip() or "HEAD"
    cards = detail.get("cards") if isinstance(detail.get("cards"), list) else []
    committed_cards = [c for c in cards if isinstance(c, dict) and str(c.get("commitSha") or "").strip()]
    fingerprint = compute_diff_fingerprint(detail)

    agg_budget = max(0, int(max_diff_chars))
    min_card_diff_budget = 240
    # Reserve compact space for omitted-cards accounting only when cards could exceed aggregate budget
    omitted_reserve = (
        min(640, max(200, agg_budget // 10))
        if (committed_cards and len(committed_cards) * min_card_diff_budget > agg_budget)
        else 0
    )
    remaining_diff = max(0, agg_budget - omitted_reserve)
    total_diff_chars = 0
    card_sections: list[str] = []
    omitted_cards: list[tuple[str, str, int]] = []
    card_changed_map: dict[str, list[str]] = {}
    card_allowed_map: dict[str, list[str]] = {}
    all_out_of_scope: list[tuple[str, str]] = []

    task_ref_safe = _sanitize_text(str(detail.get("taskRef") or ""), 80, scrub_roots=scrub_roots)

    for idx, c in enumerate(committed_cards):
        cid = str(c.get("cardId") or "").strip()
        sha = str(c.get("commitSha") or "").strip()
        role = str(c.get("assignedRole") or "").strip()
        title = _sanitize_text(str(c.get("title") or ""), 160, scrub_roots=scrub_roots)
        raw_summary_clean = _sanitize_text(str(c.get("summary") or ""), 20_000, scrub_roots=scrub_roots)
        summary_full_ref = f"teamup task inspect --task {task_ref_safe or '<REF>'} --card {cid} --full"
        goal_block = render_bounded_block(
            raw_summary_clean,
            max_chars=300,
            full_ref=summary_full_ref,
            header="首行结论",
        )
        paths = [str(p).strip() for p in (c.get("paths") or []) if str(p).strip()]
        card_allowed_map[cid] = paths
        delivery = c.get("delivery") if isinstance(c.get("delivery"), dict) else {}
        ver_cnt = int(delivery.get("verifyPassedCount") or delivery.get("verifiedCount") or 0)
        salvaged = bool(delivery.get("salvaged"))

        cards_left = len(committed_cards) - idx
        if remaining_diff >= min_card_diff_budget:
            fair_share = remaining_diff // max(1, cards_left)
            card_budget = min(remaining_diff, max(min_card_diff_budget, fair_share))
        else:
            card_budget = 0

        diff_txt, changed_files, oos_files = _collect_commit_diff_for_card(
            repo_path,
            base_commit=base_commit,
            commit_sha=sha,
            exclusive_paths=paths or None,
            budget=card_budget,
            scrub_roots=scrub_roots,
        )
        card_changed_map[cid] = changed_files
        for oos in oos_files:
            all_out_of_scope.append((cid, oos))

        if card_budget == 0:
            omitted_cards.append((cid, sha[:12], len(changed_files)))
            continue

        if diff_txt:
            diff_txt = diff_txt[:card_budget]
            remaining_diff = max(0, remaining_diff - len(diff_txt))
            total_diff_chars += len(diff_txt)

        sec_lines = [
            f"### Card `{cid}` ({role or 'worker'} | status={c.get('status')} | verifyPassed={ver_cnt} | salvaged={salvaged})",
            f"- Title: {title}",
            f"- Goal:\n{goal_block}",
            f"- Approved Paths: {', '.join(paths) if paths else '(unspecified)'}",
            f"- Commit: `{sha[:12]}`",
        ]
        if oos_files:
            safe_oos = [_sanitize_text(o, 180, scrub_roots=scrub_roots) for o in oos_files[:8]]
            sec_lines.append(f"- WARNING Out-of-scope committed files: {', '.join(safe_oos)}")
        sec_lines.append("```diff")
        sec_lines.append(diff_txt or "(no inspectable diff)")
        sec_lines.append("```")
        card_sections.append("\n".join(sec_lines))

    omitted_summary = ""
    if omitted_cards:
        footer_budget = max(0, agg_budget - total_diff_chars)
        prefix = f"## Omitted Cards Due to Aggregate Diff Budget ({len(omitted_cards)} cards — inspect locally)\n"
        entries_out: list[str] = []
        used = len(prefix)
        for o_idx, (ocid, osha, fcnt) in enumerate(omitted_cards):
            item = f"- `{ocid}` (`{osha}`, {fcnt} files)"
            rem_more = len(omitted_cards) - o_idx - 1
            more_line = f"\n- (+{rem_more} more omitted cards)" if rem_more > 0 else ""
            sep = "\n" if entries_out else ""
            if footer_budget == 0 or used + len(sep) + len(item) + len(more_line) <= footer_budget:
                entries_out.append(item)
                used += len(sep) + len(item)
            else:
                leftover = len(omitted_cards) - o_idx
                tail = f"- (+{leftover} more omitted cards)"
                if used + len(sep) + len(tail) <= footer_budget:
                    entries_out.append(tail)
                break
        omitted_summary = (prefix + "\n".join(entries_out))[:footer_budget] if footer_budget > 0 else prefix.strip()
        if footer_budget > 0:
            total_diff_chars += len(omitted_summary)

    task_title = _sanitize_text(str(detail.get("title") or ""), 200, scrub_roots=scrub_roots)
    task_scope = _sanitize_text(str(detail.get("scope") or ""), 500, scrub_roots=scrub_roots)
    lines = [
        "# Team Up Read-Only Adversarial Code Review Brief",
        f"- TaskRef: {detail.get('taskRef', '')}",
        f"- Title: {task_title}",
        f"- Scope: {task_scope}",
        f"- BaseCommit: `{base_commit[:12]}`",
        f"- DiffFingerprint: `{fingerprint[:16]}`",
        f"- CommittedCards: {len(committed_cards)} / {len(cards)}",
        "",
        "## Committed Card Diffs (Secret-Redacted)",
        "\n\n".join(card_sections) if card_sections else "(no committed cards)",
    ]
    if omitted_summary:
        lines.extend(["", omitted_summary])
    brief_text = "\n".join(lines)
    meta = {
        "diffFingerprint": fingerprint,
        "committedCardIds": [str(c.get("cardId") or "") for c in committed_cards],
        "omittedCardIds": [cid for cid, _, _ in omitted_cards],
        "totalDiffChars": total_diff_chars,
        "cardChangedMap": card_changed_map,
        "cardAllowedMap": card_allowed_map,
        "outOfScope": all_out_of_scope,
    }
    return brief_text, meta


def build_reviewer_prompt(brief_filename: str, *, lens_key: str, lens_title: str, lens_focus: str) -> str:
    return (
        f"你是 Team Up 只读对抗代码评审员，负责视角「{lens_title}」（lens={lens_key}）。\n"
        f"请仅读取当前隔离临时目录下的 `{brief_filename}`（禁止修改任何文件，禁止访问外部目录或执行写命令）。\n"
        f"审查立场：{lens_focus}\n"
        "请带着「找真问题」的对抗立场审查代码改动；不要给无根据的泛泛夸奖，也不要臆造未在 diff 中出现的缺陷。\n"
        "请严格仅输出一个完整 JSON 对象（不要输出 JSON 之外的任何前后解释文字），格式如下：\n"
        "{\n"
        '  "verdict": "pass" | "concern" | "blocker",\n'
        '  "summary": "一句中文总结本次审查结论（<=240字）",\n'
        '  "findings": [\n'
        "    {\n"
        '      "severity": "blocker" | "concern" | "info",\n'
        '      "file": "相对路径，如 src/app.py（不确定可留空字符串）",\n'
        '      "line": 42,\n'
        '      "summary": "具体问题描述与触发机制（<=240字）",\n'
        '      "suggestion": "最小精确修复建议（<=180字）"\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "规则：\n"
        "1. 只有确认存在高危安全漏洞、数据损坏、必现逻辑崩溃、写域越界或确定回归时才标 blocker；\n"
        "2. 中等边界缺陷、可维护性或潜在风险标 concern；\n"
        "3. 无真实问题时 verdict 填 pass 且 findings 为 []；\n"
        "4. summary 首行必须直接给出可执行的首行结论，细节保持精简并受预算约束。"
    )


def _normalize_finding_file(raw_file: Any) -> str:
    s = str(raw_file or "").strip().replace("\\", "/")
    if not s or "\x00" in s:
        return ""
    # Strip trailing :line or :line:col if a reviewer folded line number into file field
    if ":" in s and not (len(s) >= 2 and s[1] == ":"):
        head, tail = s.rsplit(":", 1)
        if tail.isdigit():
            s = head.strip()
    s = _strip_dot_slash(s).strip("/")
    if not s:
        return ""
    try:
        p = Path(s)
        if p.is_absolute() or p.drive or p.root or ".." in p.parts:
            return ""
    except (ValueError, OSError):
        return ""
    parts = [seg for seg in s.split("/") if seg and seg != "."]
    if not parts or any(seg == ".." for seg in parts):
        return ""
    norm = "/".join(parts)
    if norm == "*" or _is_sensitive_filename(norm):
        return ""
    # Try strict dispatch_spec normalization first, but accept valid relative paths containing [ ] @ + (e.g. Next.js routes)
    try:
        cand = normalize_exclusive_path(norm)
        if cand and cand != "*":
            norm = cand
    except ValueError:
        pass
    return _sanitize_text(norm, 180)


def _match_card_id_for_file(
    file_path: str,
    *,
    card_changed_map: dict[str, list[str]],
    card_allowed_map: dict[str, list[str]],
) -> str:
    if not file_path:
        return ""
    low = file_path.casefold()
    for cid, files in card_changed_map.items():
        if any(f.casefold() == low for f in files):
            return cid
    for cid, allowed in card_allowed_map.items():
        if allowed and _path_within_allowed(file_path, allowed):
            return cid
    return ""


def parse_reviewer_verdict(
    raw_text: str,
    *,
    role: str,
    lens_key: str,
    lens_title: str,
    scrub_roots: tuple[Path, ...] = (),
    card_changed_map: dict[str, list[str]] | None = None,
    card_allowed_map: dict[str, list[str]] | None = None,
) -> dict[str, Any] | None:
    """Strictly parse and normalize one reviewer's whole-document JSON verdict."""
    obj = _extract_json_object(raw_text)
    if not isinstance(obj, dict):
        return None
    verdict = str(obj.get("verdict") or "").strip().lower()
    if verdict not in ("pass", "concern", "blocker"):
        return None
    summary = _sanitize_text(str(obj.get("summary") or ""), 320, scrub_roots=scrub_roots)
    raw_findings = obj.get("findings")
    if raw_findings is not None and not isinstance(raw_findings, list):
        return None

    sev_map = {
        "blocker": "blocker",
        "p0": "blocker",
        "critical": "blocker",
        "concern": "concern",
        "p1": "concern",
        "warning": "concern",
        "info": "info",
        "p2": "info",
        "note": "info",
    }
    all_findings: list[dict[str, Any]] = []
    c_changed = card_changed_map or {}
    c_allowed = card_allowed_map or {}
    # Parse and evaluate ALL findings BEFORE applying the display cap so an over-cap
    # blocker (e.g. 13th finding after 12 info notes) can NEVER be truncated away!
    for item in (raw_findings or []):
        if not isinstance(item, dict):
            continue
        raw_sev = str(item.get("severity") or "").strip().lower()
        sev = sev_map.get(raw_sev)
        if not sev:
            continue
        f_file = _normalize_finding_file(item.get("file"))
        raw_line = item.get("line")
        f_line: int | None = None
        if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line >= 1:
            f_line = raw_line
        elif isinstance(raw_line, str) and raw_line.strip().isdigit() and int(raw_line.strip()) >= 1:
            f_line = int(raw_line.strip())
        f_sug = _sanitize_text(str(item.get("suggestion") or item.get("fix") or ""), 240, scrub_roots=scrub_roots)
        f_summary = _sanitize_text(
            str(item.get("summary") or item.get("message") or item.get("title") or item.get("description") or item.get("reason") or ""),
            320,
            scrub_roots=scrub_roots,
        )
        if not f_summary:
            loc_str = f"{f_file}:{f_line}" if (f_file and f_line) else f_file
            if sev == "blocker":
                if f_sug:
                    f_summary = f_sug
                elif loc_str:
                    f_summary = f"评审员在 {loc_str} 标记阻断项，请核查改动。"
                else:
                    f_summary = "评审员标记为阻断项，请核查改动。"
            elif sev == "concern":
                if f_sug:
                    f_summary = f_sug
                elif loc_str:
                    f_summary = f"评审员在 {loc_str} 标记需关注项，请核查。"
                else:
                    f_summary = "评审员标记需关注项，请核查。"
            else:
                if not f_sug:
                    continue
                f_summary = f_sug
        matched_card = _match_card_id_for_file(f_file, card_changed_map=c_changed, card_allowed_map=c_allowed)
        all_findings.append({
            "role": role,
            "lens": lens_key,
            "lensLabel": lens_title,
            "severity": sev,
            "file": f_file,
            "line": f_line,
            "cardId": matched_card,
            "summary": f_summary,
            "suggestion": f_sug,
        })

    # Consistency invariants evaluated across ALL parsed findings BEFORE display capping:
    # never allow a blocker finding under a 'pass'/'concern' verdict, and ALWAYS honor
    # reviewer-level 'blocker' even when findings contain only concerns/info or are empty.
    if any(f["severity"] == "blocker" for f in all_findings):
        verdict = "blocker"
    elif verdict == "blocker":
        all_findings.insert(0, {
            "role": role,
            "lens": lens_key,
            "lensLabel": lens_title,
            "severity": "blocker",
            "file": "",
            "line": None,
            "cardId": "",
            "summary": summary or "评审员标记为阻断，请核查改动。",
            "suggestion": "",
        })
    elif verdict == "pass" and any(f["severity"] == "concern" for f in all_findings):
        verdict = "concern"

    # Prioritize blocker > concern > info before capping display list so blockers are never dropped
    sev_rank = {"blocker": 0, "concern": 1, "info": 2}
    findings = sorted(all_findings, key=lambda f: sev_rank.get(f["severity"], 3))[:_MAX_REVIEW_FINDINGS_PER_REVIEWER]

    if not summary:
        if verdict == "pass":
            summary = "未发现阻断或明显回归风险。"
        elif verdict == "concern":
            summary = f"发现 {len(all_findings)} 项需要关注的风险点。"
        else:
            summary = f"发现 {sum(1 for f in all_findings if f['severity'] == 'blocker')} 项阻断问题。"

    return {
        "verdict": verdict,
        "summary": summary,
        "conclusion": extract_first_line_conclusion(summary),
        "findings": findings,
    }


def select_review_roles(
    clis: dict[str, HostCliInfo],
    *,
    mode: str = "committee",
    contract_verifier: Callable[[HostCliInfo], tuple[bool, str]] | None = None,
    author_roles: Sequence[str] | None = None,
) -> list[str]:
    """Select verified read-only sandboxed reviewer roles (ONLY codex / antigravity)."""
    verifier = contract_verifier or (lambda c: verify_advisor_cli_contract(c, allow_probe=False))
    verified: list[str] = []
    for role in ADVISOR_PRIORITY_ORDER:
        cli = clis.get(role)
        if not cli or not cli.configured or cli.status != "ready":
            continue
        ok, _ = verifier(cli)
        if ok:
            verified.append(role)
    active_verified = [r for r in verified if not is_reviewer_in_cooldown(r)]
    if active_verified:
        verified = active_verified
    max_reviewers = 1 if mode == "advisor" else 2
    if author_roles is not None:
        selection = select_heterogeneous_reviewers(
            author_roles,
            verified,
            max_reviewers=max_reviewers,
        )
        selected = list(selection.get("selected") or [])
        if selected:
            return selected
        # P0: all verified reviewers authored cards on this run — never return [] while
        # verified reviewers exist (that would deadlock the Turbo auto-review gate).
        return verified[:max_reviewers]
    return verified[:max_reviewers]


def _run_single_reviewer(
    cli: HostCliInfo,
    *,
    brief_text: str,
    lens_key: str,
    lens_title: str,
    lens_focus: str,
    timeout_seconds: int,
    scrub_roots: tuple[Path, ...],
    card_changed_map: dict[str, list[str]],
    card_allowed_map: dict[str, list[str]],
    cancel_check: Callable[[], bool] | None = None,
    contract_verifier: Callable[[HostCliInfo], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    role = cli.role

    if contract_verifier is not None:
        ok_c, reason_c = contract_verifier(cli)
        if not ok_c:
            return {
                "role": role,
                "lens": lens_key,
                "lensLabel": lens_title,
                "status": "error",
                "verdict": "blocker",
                "reasonCode": reason_c,
                "summary": f"只读评审端 {role} 合约校验未通过（{reason_c}）",
                "findings": [],
                "elapsedSec": round(time.monotonic() - started, 2),
            }

    temp_dir: Path | None = None
    try:
        temp_dir = Path(tempfile.mkdtemp(prefix=f"teamup-review-{role}-"))
        brief_path = temp_dir / "review-brief.md"
        brief_path.write_text(brief_text, encoding="utf-8")
        try:
            os.chmod(brief_path, stat.S_IREAD)
        except OSError:
            pass

        prompt = build_reviewer_prompt(
            "review-brief.md",
            lens_key=lens_key,
            lens_title=lens_title,
            lens_focus=lens_focus,
        )
        env = _child_env(role, cli_info=cli)

        early_done_at: list[float | None] = [None]
        early_stop_requested = {"done": False}
        partial_line = [""]
        utf8_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")

        def _on_output(label: str, chunk: bytes) -> None:
            if label != "stdout" or early_done_at[0] is not None:
                return
            text = partial_line[0] + utf8_dec.decode(chunk, final=False)
            lines = text.split("\n")
            partial_line[0] = lines.pop()[-131072:]
            for ln in lines:
                s = ln.strip()
                if not s.startswith("{"):
                    continue
                try:
                    ev = json.loads(s)
                except ValueError:
                    continue
                if isinstance(ev, dict) and _is_terminal_worker_event(role, ev):
                    early_done_at[0] = time.monotonic()
                    return

        def _cancelled() -> bool:
            if cancel_check and cancel_check():
                return True
            done_at = early_done_at[0]
            if done_at is not None and time.monotonic() - done_at >= 5.0:
                early_stop_requested["done"] = True
                return True
            return False

        if contract_verifier is None:
            with _hold_verified_advisor_exe(cli) as (held, fail_reason):
                if held is None:
                    return {
                        "role": role,
                        "lens": lens_key,
                        "lensLabel": lens_title,
                        "status": "error",
                        "verdict": "blocker",
                        "reasonCode": fail_reason,
                        "summary": f"只读评审端 {role} 签名/路径锁定失败（{fail_reason}）",
                        "findings": [],
                        "elapsedSec": round(time.monotonic() - started, 2),
                    }
                ok_att, att_reason = _attest_held_identity(role, held, use_cache=True)
                if not ok_att:
                    return {
                        "role": role,
                        "lens": lens_key,
                        "lensLabel": lens_title,
                        "status": "error",
                        "verdict": "blocker",
                        "reasonCode": att_reason,
                        "summary": f"只读评审端 {role} 合约校验失败（{att_reason}）",
                        "findings": [],
                        "elapsedSec": round(time.monotonic() - started, 2),
                    }
                pinned_cli = HostCliInfo(
                    role=cli.role,
                    configured=cli.configured,
                    exe=str(held["path"]),
                    version=cli.version,
                    status=cli.status,
                    reason=cli.reason,
                    extra=dict(cli.extra or {}),
                )
                argv = build_advisor_argv(pinned_cli, temp_dir=temp_dir, prompt=prompt)
                proc = run_headless_process(
                    argv,
                    temp_dir,
                    timeout=float(timeout_seconds),
                    stall_timeout=float(timeout_seconds),
                    no_fs_change_timeout=None,
                    output_limit=4 * 1024 * 1024,
                    env=env,
                    use_default_desktop=(role == "codex"),
                    ignore_stderr_activity=True,
                    on_output=_on_output,
                    cancelled=_cancelled,
                )
        else:
            argv = build_advisor_argv(cli, temp_dir=temp_dir, prompt=prompt)
            proc = run_headless_process(
                argv,
                temp_dir,
                timeout=float(timeout_seconds),
                stall_timeout=float(timeout_seconds),
                no_fs_change_timeout=None,
                output_limit=4 * 1024 * 1024,
                env=env,
                use_default_desktop=(role == "codex"),
                ignore_stderr_activity=True,
                on_output=_on_output,
                cancelled=_cancelled,
            )

        elapsed = round(time.monotonic() - started, 2)
        # Only allow non-zero exit / cancelled status when our own internal early-stop triggered
        # after observing a verified terminal JSONL event on stdout (never mask real crashes/exits).
        internal_early_stop = bool(
            early_stop_requested["done"]
            and early_done_at[0] is not None
            and proc.status == "cancelled"
            and not (cancel_check and cancel_check())
        )
        if proc.status in ("timeout", "timed_out", "stalled", "zero_progress_stalled"):
            return {
                "role": role,
                "lens": lens_key,
                "lensLabel": lens_title,
                "status": "timed_out",
                "verdict": "blocker",
                "reasonCode": "review_timed_out",
                "summary": f"{role} 评审超时（{timeout_seconds}s）",
                "findings": [],
                "elapsedSec": elapsed,
            }
        if proc.status == "output_limit":
            return {
                "role": role,
                "lens": lens_key,
                "lensLabel": lens_title,
                "status": "error",
                "verdict": "blocker",
                "reasonCode": "review_output_limit",
                "summary": f"{role} 评审输出超过上限",
                "findings": [],
                "elapsedSec": elapsed,
            }
        if proc.status == "cancelled" and not internal_early_stop:
            return {
                "role": role,
                "lens": lens_key,
                "lensLabel": lens_title,
                "status": "error",
                "verdict": "blocker",
                "reasonCode": "review_cancelled",
                "summary": f"{role} 评审已取消",
                "findings": [],
                "elapsedSec": elapsed,
            }
        if not internal_early_stop and (proc.status != "exited" or proc.exit_code != 0):
            r_code = f"review_exit_{proc.exit_code}" if proc.exit_code != 0 else f"review_status_{proc.status}"
            return {
                "role": role,
                "lens": lens_key,
                "lensLabel": lens_title,
                "status": "error",
                "verdict": "blocker",
                "reasonCode": r_code,
                "summary": f"{role} 评审进程异常退出（status={proc.status}, code={proc.exit_code}）",
                "findings": [],
                "elapsedSec": elapsed,
            }

        raw_stdout = proc.stdout if isinstance(proc.stdout, (bytes, bytearray)) else str(proc.stdout or "").encode("utf-8", errors="replace")
        parsed_ok, _sess_id, actual_model, raw_summary = parse_worker_output(role, bytes(raw_stdout))
        if not parsed_ok:
            return {
                "role": role,
                "lens": lens_key,
                "lensLabel": lens_title,
                "status": "invalid_output",
                "verdict": "blocker",
                "reasonCode": "review_output_unparsed",
                "summary": f"{role} 未输出合法终态摘要",
                "findings": [],
                "elapsedSec": elapsed,
            }

        verdict_obj = parse_reviewer_verdict(
            str(raw_summary or ""),
            role=role,
            lens_key=lens_key,
            lens_title=lens_title,
            scrub_roots=scrub_roots,
            card_changed_map=card_changed_map,
            card_allowed_map=card_allowed_map,
        )
        if verdict_obj is None:
            return {
                "role": role,
                "lens": lens_key,
                "lensLabel": lens_title,
                "status": "invalid_output",
                "verdict": "blocker",
                "reasonCode": "review_invalid_json",
                "summary": f"{role} 评审输出不符合结构化 JSON 协议",
                "findings": [],
                "elapsedSec": elapsed,
            }
        return {
            "role": role,
            "lens": lens_key,
            "lensLabel": lens_title,
            "status": "completed",
            "verdict": verdict_obj["verdict"],
            "reasonCode": "ok",
            "summary": verdict_obj["summary"],
            "conclusion": verdict_obj.get("conclusion") or extract_first_line_conclusion(verdict_obj["summary"]),
            "findings": verdict_obj["findings"],
            "actualModel": str(actual_model or ""),
            "elapsedSec": elapsed,
        }
    except Exception as exc:
        return {
            "role": role,
            "lens": lens_key,
            "lensLabel": lens_title,
            "status": "error",
            "verdict": "blocker",
            "reasonCode": "review_exception",
            "summary": _sanitize_text(f"{role} 评审异常: {exc}", 240, scrub_roots=scrub_roots),
            "findings": [],
            "elapsedSec": round(time.monotonic() - started, 2),
        }
    finally:
        if temp_dir is not None:
            safe_remove_tree_no_follow(temp_dir)


def aggregate_committee_verdict(
    reviewer_results: list[dict[str, Any]],
    *,
    task_ref: str,
    mode: str,
    diff_fingerprint: str,
    triggered_by: str,
    expected_reviewers: int,
    out_of_scope: list[tuple[str, str]] | None = None,
    scrub_roots: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Fail-closed aggregation across independent read-only reviewers."""
    all_findings: list[dict[str, Any]] = []
    for cid, oos in (out_of_scope or [])[:8]:
        safe_oos = _sanitize_text(oos, 180, scrub_roots=scrub_roots)
        all_findings.append({
            "role": "system",
            "lens": "scope_gate",
            "lensLabel": "写域门禁",
            "severity": "blocker",
            "file": safe_oos,
            "line": None,
            "cardId": cid,
            "summary": f"提交包含批准路径外的文件：{safe_oos}",
            "suggestion": "移除越界改动或调整批准写域后重新提交。",
        })

    for rr in reviewer_results:
        for f in rr.get("findings") or []:
            all_findings.append(f)

    completed = [r for r in reviewer_results if r.get("status") == "completed"]
    failed = [r for r in reviewer_results if r.get("status") != "completed"]
    reviewer_blockers = [r for r in completed if str(r.get("verdict") or "").strip().lower() == "blocker"]
    blocker_cnt = sum(1 for f in all_findings if f.get("severity") == "blocker")
    effective_blocker_cnt = max(blocker_cnt, len(reviewer_blockers))
    concern_cnt = sum(1 for f in all_findings if f.get("severity") == "concern")

    incomplete = bool(failed) or len(completed) == 0
    degraded_single = mode == "committee" and expected_reviewers < 2 and len(completed) == 1
    timeout_degraded = False
    all_failed_timed_out = bool(failed) and all(r.get("status") == "timed_out" for r in failed)

    if effective_blocker_cnt > 0 or len(completed) == 0:
        verdict = "blocker"
        blocks_release = True
    elif all_failed_timed_out:
        # Single-reviewer timeout downgrade: at least one reviewer completed with zero blockers
        # and every failed reviewer was strictly timed_out (never non-timeout errors).
        blocks_release = False
        degraded_single = True
        timeout_degraded = True
        if concern_cnt > 0 or any(r.get("verdict") == "concern" for r in completed):
            verdict = "concern"
        else:
            verdict = "pass"
    elif failed:
        # Fail closed on non-timeout partial committee failure (crash/invalid_output/contract error).
        verdict = "concern"
        blocks_release = True
    elif concern_cnt > 0 or any(r.get("verdict") == "concern" for r in completed):
        verdict = "concern"
        blocks_release = False
    else:
        verdict = "pass"
        blocks_release = False

    if blocker_cnt > 0:
        summary = f"多端只读对抗审查发现 {blocker_cnt} 项阻断问题（另 {concern_cnt} 项关注），已阻止自动放行。"
    elif reviewer_blockers:
        summary = f"多端只读对抗审查有 {len(reviewer_blockers)} 位评审员给出阻断结论（另 {concern_cnt} 项关注），已阻止自动放行。"
    elif len(completed) == 0:
        summary = "只读对抗审查未能完成任何有效评审，按 fail-closed 原则暂停自动放行。"
    elif timeout_degraded:
        timed_out_names = "、".join(str(r.get("role") or "") for r in failed)
        completed_names = " + ".join(str(r.get("role") or "") for r in completed)
        if concern_cnt > 0 or verdict == "concern":
            summary = f"未发现阻断问题，提出 {concern_cnt} 项值得关注的优化建议（{timed_out_names} 评审超时已降级单审放行）。"
        else:
            summary = f"单端只读评审（{completed_names}）通过，未发现阻断问题（{timed_out_names} 评审超时已降级单审放行）。"
    elif failed:
        failed_names = "、".join(str(r.get("role") or "") for r in failed)
        summary = f"评审委员会未完整完成（{failed_names} 异常/超时），请复核后重试或人工放行。"
    elif concern_cnt > 0:
        summary = f"未发现阻断问题，提出 {concern_cnt} 项值得关注的优化建议。"
    else:
        if degraded_single:
            summary = f"单端只读评审（{completed[0]['role']}，另一只读端未就绪）未发现阻断或回归问题。"
        else:
            names = " + ".join(str(r.get("role") or "") for r in completed)
            summary = f"只读对抗评审（{names}）全员通过，未发现阻断问题。"

    redacted_summary = redact_secrets_only(summary)
    conclusion = extract_first_line_conclusion(redacted_summary)

    reviewers_out = []
    for r in reviewer_results:
        raw_reviewer_summary = redact_secrets_only(str(r.get("summary") or ""))
        reviewer_bounded = format_bounded_payload(
            raw_reviewer_summary,
            max_chars=600,
            full_ref=f"teamup task inspect --task {task_ref} --full",
        )
        reviewers_out.append({
            "role": r.get("role", ""),
            "lens": r.get("lens", ""),
            "lensLabel": r.get("lensLabel", ""),
            "status": r.get("status", "error"),
            "verdict": r.get("verdict", "blocker"),
            "reasonCode": r.get("reasonCode", ""),
            "summary": reviewer_bounded["preview"],
            "conclusion": str(r.get("conclusion") or extract_first_line_conclusion(raw_reviewer_summary)),
            "actualModel": r.get("actualModel", ""),
            "elapsedSec": r.get("elapsedSec", 0.0),
        })

    return {
        "taskRef": task_ref,
        "mode": mode,
        "verdict": verdict,
        "blocksRelease": blocks_release,
        "independentReview": True,
        "advisoryOnly": False,
        "reviewSource": "local_readonly_committee",
        "triggeredBy": triggered_by,
        "diffFingerprint": diff_fingerprint,
        "incomplete": incomplete,
        "degradedSingleReviewer": degraded_single,
        "timeoutDegraded": timeout_degraded,
        "blockerCount": effective_blocker_cnt,
        "concernCount": concern_cnt,
        "summary": redacted_summary,
        "conclusion": conclusion,
        "findings": all_findings,
        "reviewers": reviewers_out,
        "createdAt": _utcnow_iso(),
    }


def run_review_committee(
    detail: dict[str, Any],
    repo_path: Path,
    clis: dict[str, HostCliInfo],
    *,
    mode: str = "committee",
    triggered_by: str = "manual",
    timeout_seconds: int | None = None,
    cancel_check: Callable[[], bool] | None = None,
    contract_verifier: Callable[[HostCliInfo], tuple[bool, str]] | None = None,
    author_roles: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run read-only adversarial code review across verified sandboxed roles (`codex` / `antigravity`)."""
    eff_timeout = _configured_review_timeout_sec() if timeout_seconds is None else int(timeout_seconds)
    norm_mode = "advisor" if str(mode or "").strip().lower() == "advisor" else "committee"
    task_ref = str(detail.get("taskRef") or "")
    brief_text, brief_meta = build_review_brief(detail, repo_path)
    fingerprint = brief_meta["diffFingerprint"]
    scrub_roots = (repo_path,)

    if not brief_meta["committedCardIds"]:
        raise ValueError("review_no_committed_changes")

    # Select verified roles (allow live probe on manual/auto run when cache is cold)
    probe_verifier = contract_verifier or (lambda c: verify_advisor_cli_contract(c, allow_probe=True))
    roles = select_review_roles(
        clis, mode=norm_mode, contract_verifier=probe_verifier, author_roles=author_roles
    )
    if not roles:
        raise ValueError("review_no_verified_reviewer")

    assignments: list[tuple[HostCliInfo, str, str, str]] = []
    if norm_mode == "advisor" or len(roles) == 1:
        lk, lt, lf = SINGLE_ADVISOR_LENS if norm_mode == "advisor" else COMMITTEE_LENSES[0]
        assignments.append((clis[roles[0]], lk, lt, lf))
    else:
        for idx, role in enumerate(roles[:2]):
            lk, lt, lf = COMMITTEE_LENSES[idx]
            assignments.append((clis[role], lk, lt, lf))

    results_by_idx: dict[int, dict[str, Any]] = {}
    if len(assignments) == 1:
        cli0, lk, lt, lf = assignments[0]
        results_by_idx[0] = _run_single_reviewer(
            cli0,
            brief_text=brief_text,
            lens_key=lk,
            lens_title=lt,
            lens_focus=lf,
            timeout_seconds=eff_timeout,
            scrub_roots=scrub_roots,
            card_changed_map=brief_meta["cardChangedMap"],
            card_allowed_map=brief_meta["cardAllowedMap"],
            cancel_check=cancel_check,
            contract_verifier=contract_verifier,
        )
    else:
        with ThreadPoolExecutor(max_workers=len(assignments), thread_name_prefix="teamup-review") as pool:
            fut_map = {
                pool.submit(
                    _run_single_reviewer,
                    cli_i,
                    brief_text=brief_text,
                    lens_key=lk,
                    lens_title=lt,
                    lens_focus=lf,
                    timeout_seconds=eff_timeout,
                    scrub_roots=scrub_roots,
                    card_changed_map=brief_meta["cardChangedMap"],
                    card_allowed_map=brief_meta["cardAllowedMap"],
                    cancel_check=cancel_check,
                    contract_verifier=contract_verifier,
                ): idx
                for idx, (cli_i, lk, lt, lf) in enumerate(assignments)
            }
            for fut in as_completed(fut_map):
                idx = fut_map[fut]
                results_by_idx[idx] = fut.result()

    ordered_results = [results_by_idx[i] for i in range(len(assignments))]
    for rr in ordered_results:
        record_reviewer_outcome(str(rr.get("role") or ""), str(rr.get("status") or ""))
    return aggregate_committee_verdict(
        ordered_results,
        task_ref=task_ref,
        mode=norm_mode,
        diff_fingerprint=fingerprint,
        triggered_by=triggered_by,
        expected_reviewers=len(assignments),
        out_of_scope=brief_meta["outOfScope"],
        scrub_roots=scrub_roots,
    )


def build_rework_plan_from_review(
    detail: dict[str, Any],
    review_result: dict[str, Any],
    *,
    requested_card_ids: list[str] | None = None,
) -> dict[str, str]:
    """Map review blocker/concern findings to concrete per-card `[REVIEW_COMMITTEE_FEEDBACK]` strings."""
    cards = [c for c in (detail.get("cards") or []) if isinstance(c, dict)]
    reworkable_ids = {
        str(c.get("cardId") or "")
        for c in cards
        if c.get("status") in ("passed", "failed_exhausted", "blocked_non_retryable")
    }
    if requested_card_ids is not None:
        target_ids = [cid for cid in requested_card_ids if cid in reworkable_ids]
        if not target_ids:
            # Explicit card_ids did not match any reworkable card -> fail closed instead of reworking all cards
            return {}
    else:
        target_ids = []

    findings = [
        f for f in (review_result.get("findings") or [])
        if isinstance(f, dict) and f.get("severity") in ("blocker", "concern")
    ]
    by_card: dict[str, list[dict[str, Any]]] = {}
    unassigned: list[dict[str, Any]] = []
    for f in findings:
        cid = str(f.get("cardId") or "").strip()
        if not cid and f.get("file"):
            f_path = str(f.get("file"))
            for c in cards:
                c_paths = [str(p) for p in (c.get("paths") or []) if str(p).strip()]
                if c_paths and _path_within_allowed(f_path, c_paths):
                    cid = str(c.get("cardId") or "")
                    break
        if cid and cid in reworkable_ids:
            by_card.setdefault(cid, []).append(f)
        else:
            unassigned.append(f)

    if not target_ids:
        if by_card:
            target_ids = list(by_card.keys())
        else:
            # Findings are task-wide (no specific file matched) -> rework all passed cards
            target_ids = [str(c.get("cardId") or "") for c in cards if c.get("status") == "passed"]

    feedback_map: dict[str, str] = {}
    safe_task_ref = _sanitize_text(str(detail.get("taskRef") or ""), 80)
    for cid in target_ids:
        items = list(by_card.get(cid, [])) + unassigned
        full_ref = f"teamup task inspect --task {safe_task_ref or '<REF>'} --card {cid} --full"
        if not items:
            summary_txt = _sanitize_text(str(review_result.get("summary") or "请根据评审意见复查并修复问题。"), 1400)
            block = render_bounded_block(
                summary_txt,
                max_chars=1300,
                full_ref=full_ref,
                header="首行结论",
            )
            feedback_map[cid] = _sanitize_text(f"[REVIEW_COMMITTEE_FEEDBACK]\n{block}", 1800)
            continue
        item_lines: list[str] = []
        for idx, f in enumerate(items[:8], 1):
            sev = str(f.get("severity") or "concern").upper()
            loc = f"{f.get('file')}:{f.get('line')}" if f.get("file") and f.get("line") else (str(f.get("file") or "") or "全局")
            sug = f" | 建议: {f['suggestion']}" if f.get("suggestion") else ""
            item_lines.append(f"{idx}. [{sev}] ({loc}) {f.get('summary', '')}{sug}")
        conclusion_src = str(review_result.get("summary") or "").strip()
        if not conclusion_src:
            conclusion_src = str(items[0].get("summary") or "请根据评审意见修复问题。").strip()
        conclusion_line = extract_first_line_conclusion(conclusion_src) or "请根据评审意见修复问题。"
        block_source = "\n".join([conclusion_line, *item_lines])
        block = render_bounded_block(
            block_source,
            max_chars=1300,
            full_ref=full_ref,
            header="首行结论",
        )
        lines = [
            "[REVIEW_COMMITTEE_FEEDBACK]（只读多端对抗评审会提出的必改项，请仅在批准写域内逐条修复并重新验证）",
            block,
        ]
        feedback_map[cid] = _sanitize_text("\n".join(lines), 1800)
    return feedback_map
