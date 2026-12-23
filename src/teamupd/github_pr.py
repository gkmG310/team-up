"""Zero-dependency GitHub PR delivery (`gh pr create`/`edit`) and SHA-deduped review entry point."""
from __future__ import annotations

import inspect
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable
import uuid

from trisession.readable_diff import redact_secrets_only

from .env_sync import windows_no_window_kwargs
from .pr_review_loop import (
    VALID_VERDICTS,
    PrReviewLedger,
    fetch_pr_metadata,
)

__all__ = [
    "is_valid_git_branch_name",
    "create_or_update_github_pr",
    "run_deduped_pr_review",
]

_BRANCH_ALLOWED_RE = re.compile(r"^[A-Za-z0-9._/@+-]{1,255}$")
_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_PR_URL_RE = re.compile(r"https://[^\s\"'<>]+/pull/(\d+)\b")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_TITLE_MAX_CHARS = 200
_ERR_MAX_CHARS = 400
_TERMINAL_VERDICTS = frozenset(("approved", "changes_requested", "commented"))


def is_valid_git_branch_name(branch: object) -> bool:
    """Strictly validate a Git branch name and reject option-injection / traversal patterns."""
    if not isinstance(branch, str):
        return False
    if not branch or branch != branch.strip():
        return False
    if branch.startswith("-"):
        return False
    if not _BRANCH_ALLOWED_RE.fullmatch(branch):
        return False
    if ".." in branch or "//" in branch or "@{" in branch or "/." in branch:
        return False
    if branch.startswith("/") or branch.endswith("/") or branch.startswith(".") or branch.endswith("."):
        return False
    if branch.endswith(".lock") or branch == "@":
        return False
    return True


def _sanitize_title(raw_title: object) -> str:
    if not isinstance(raw_title, str):
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw_title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return ""
    cleaned = redact_secrets_only(cleaned)
    return cleaned[:_TITLE_MAX_CHARS].strip()


def _sanitize_error(raw: object) -> str:
    txt = _CONTROL_CHARS_RE.sub(" ", str(raw or "")).strip()
    return redact_secrets_only(txt)[:_ERR_MAX_CHARS]


def _invoke_runner(
    argv: list[str],
    *,
    cwd: Path,
    input_text: str | None = None,
    runner: Callable[..., Any] | None = None,
    timeout: float = 30.0,
) -> Any:
    if runner is None:
        return subprocess.run(
            argv,
            cwd=str(cwd),
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **windows_no_window_kwargs(),
        )

    try:
        sig = inspect.signature(runner)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if has_var_kw or "cwd" in params:
            kwargs["cwd"] = cwd
        if has_var_kw or "input" in params:
            kwargs["input"] = input_text
        return runner(argv, **kwargs)
    except (TypeError, ValueError):
        return runner(argv)


def _proc_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")


def _classify_gh_error(stderr: str, stdout: str, default_code: str) -> str:
    combined = f"{stderr} {stdout}".lower()
    if any(
        tok in combined
        for tok in (
            "not logged into any github hosts",
            "gh auth login",
            "authentication",
            "http 401",
            "bad credentials",
            "invalid token",
            "token expired",
        )
    ):
        return "gh_auth_error"
    return default_code


def _redact_findings_value(val: Any) -> Any:
    if isinstance(val, str):
        return redact_secrets_only(val)
    if isinstance(val, list):
        return [_redact_findings_value(item) for item in val]
    if isinstance(val, tuple):
        return [_redact_findings_value(item) for item in val]
    if isinstance(val, dict):
        return {
            (redact_secrets_only(k) if isinstance(k, str) else k): _redact_findings_value(v)
            for k, v in val.items()
        }
    return val


def _safe_record_review(
    ledger: PrReviewLedger,
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    verdict: str,
    summary: str = "",
    reviewer_role: str = "",
    findings_count: int = 0,
    review_id: str = "",
    claim_gen: int | None = None,
) -> tuple[bool, str]:
    try:
        ledger.record_review(
            repo,
            pr_number,
            head_sha,
            verdict=verdict,
            reviewer_role=reviewer_role,
            summary=summary,
            findings_count=findings_count,
            review_id=review_id,
            claim_gen=claim_gen,
        )
        return True, ""
    except Exception as exc:
        return False, _sanitize_error(exc)


def _extract_pr_url_and_number(stdout: str) -> tuple[str, int | None]:
    match = _PR_URL_RE.search(stdout)
    if not match:
        return "", None
    return match.group(0), int(match.group(1))


def create_or_update_github_pr(
    repo_path: Path | str,
    *,
    task_ref: str,
    title: str,
    body: str = "",
    base_branch: str = "main",
    head_branch: str = "",
    draft: bool = False,
    dry_run: bool = False,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Create a new GitHub PR or update an existing open PR for `(head_branch, base_branch)`.

    - Strictly validates branch names to prevent CLI option injection.
    - Passes PR body exclusively via stdin (`--body-file -`) after `redact_secrets_only`.
    - Never throws raw unredacted secrets on `gh` errors; returns structured `{ok: False, code, error}`.
    """
    _ = str(task_ref or "").strip()
    repo_dir = Path(repo_path)

    if not is_valid_git_branch_name(base_branch):
        return {
            "ok": False,
            "code": "invalid_base_branch",
            "error": _sanitize_error(f"非法 base 分支名: {base_branch!r}"),
        }
    clean_base = base_branch

    clean_title = _sanitize_title(title)
    if not clean_title:
        return {
            "ok": False,
            "code": "invalid_title",
            "error": "PR 标题不能为空",
        }
    clean_body = redact_secrets_only(str(body or ""))

    clean_head = str(head_branch or "")
    if clean_head:
        if clean_head == "HEAD":
            return {
                "ok": False,
                "code": "detached_head",
                "error": "拒绝在 HEAD 游离态创建或更新 PR",
            }
        if not is_valid_git_branch_name(clean_head):
            return {
                "ok": False,
                "code": "invalid_head_branch",
                "error": _sanitize_error(f"非法 head 分支名: {clean_head!r}"),
            }
    elif not dry_run:
        try:
            git_bin = "git"
            if runner is None:
                found_git = shutil.which("git")
                if not found_git:
                    return {
                        "ok": False,
                        "code": "git_not_found",
                        "error": "未找到 git 可执行文件，无法获取当前分支",
                    }
                git_bin = str(Path(found_git).resolve())
            proc = _invoke_runner(
                [git_bin, "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=repo_dir,
                runner=runner,
                timeout=15.0,
            )
        except Exception as exc:
            return {
                "ok": False,
                "code": "git_branch_failed",
                "error": _sanitize_error(f"获取当前分支失败: {exc}"),
            }
        rc = getattr(proc, "returncode", None)
        out = _proc_text(getattr(proc, "stdout", "")).strip()
        err = _proc_text(getattr(proc, "stderr", "")).strip()
        if rc != 0 or not out:
            return {
                "ok": False,
                "code": "git_branch_failed",
                "error": _sanitize_error(err or out or "git rev-parse 失败"),
            }
        if out == "HEAD":
            return {
                "ok": False,
                "code": "detached_head",
                "error": "当前仓库处于 HEAD 游离态，无法创建或更新 PR",
            }
        if not is_valid_git_branch_name(out):
            return {
                "ok": False,
                "code": "invalid_head_branch",
                "error": _sanitize_error(f"当前分支名不合法: {out!r}"),
            }
        clean_head = out

    if clean_head and clean_head == clean_base:
        return {
            "ok": False,
            "code": "same_branch",
            "error": f"head 分支与 base 分支相同（{clean_base}），已拒绝",
        }

    create_preview = [
        "gh",
        "pr",
        "create",
        "--base",
        clean_base,
    ]
    if clean_head:
        create_preview.extend(["--head", clean_head])
    create_preview.extend([
        "--title",
        clean_title,
        "--body-file",
        "-",
    ])
    if draft:
        create_preview.append("--draft")

    if dry_run:
        return {
            "ok": True,
            "action": "dry_run",
            "headBranch": clean_head,
            "baseBranch": clean_base,
            "title": clean_title,
            "draft": bool(draft),
            "commandPreview": create_preview,
        }

    if runner is None:
        gh_exe = shutil.which("gh")
        if not gh_exe:
            return {
                "ok": False,
                "code": "gh_not_found",
                "error": "未检测到 gh CLI（请先安装并执行 gh auth login）",
            }
        gh_bin = str(Path(gh_exe).resolve())
    else:
        gh_bin = "gh"

    list_argv = [
        gh_bin,
        "pr",
        "list",
        "--head",
        clean_head,
        "--base",
        clean_base,
        "--state",
        "open",
        "--json",
        "number,url,title",
    ]
    try:
        list_proc = _invoke_runner(list_argv, cwd=repo_dir, runner=runner, timeout=30.0)
    except Exception as exc:
        return {
            "ok": False,
            "code": "gh_list_failed",
            "error": _sanitize_error(f"查询已有 PR 失败: {exc}"),
        }

    list_rc = getattr(list_proc, "returncode", None)
    list_out = _proc_text(getattr(list_proc, "stdout", "")).strip()
    list_err = _proc_text(getattr(list_proc, "stderr", "")).strip()
    if list_rc != 0:
        return {
            "ok": False,
            "code": _classify_gh_error(list_err, list_out, "gh_list_failed"),
            "error": _sanitize_error(list_err or list_out or f"gh pr list 退出码 {list_rc}"),
        }

    try:
        existing_prs = json.loads(list_out) if list_out else []
    except ValueError as exc:
        return {
            "ok": False,
            "code": "gh_list_invalid_json",
            "error": _sanitize_error(f"gh pr list 输出非法 JSON: {exc}"),
        }

    if isinstance(existing_prs, list) and existing_prs:
        first = existing_prs[0] if isinstance(existing_prs[0], dict) else {}
        pr_num = first.get("number")
        pr_url = str(first.get("url") or "").strip()
        if isinstance(pr_num, int) and not isinstance(pr_num, bool) and pr_num > 0:
            edit_argv = [
                gh_bin,
                "pr",
                "edit",
                str(pr_num),
                "--title",
                clean_title,
                "--body-file",
                "-",
            ]
            try:
                edit_proc = _invoke_runner(
                    edit_argv,
                    cwd=repo_dir,
                    input_text=clean_body,
                    runner=runner,
                    timeout=30.0,
                )
            except Exception as exc:
                return {
                    "ok": False,
                    "code": "gh_edit_failed",
                    "error": _sanitize_error(f"更新 PR #{pr_num} 失败: {exc}"),
                }
            edit_rc = getattr(edit_proc, "returncode", None)
            edit_out = _proc_text(getattr(edit_proc, "stdout", "")).strip()
            edit_err = _proc_text(getattr(edit_proc, "stderr", "")).strip()
            if edit_rc != 0:
                return {
                    "ok": False,
                    "code": _classify_gh_error(edit_err, edit_out, "gh_edit_failed"),
                    "error": _sanitize_error(edit_err or edit_out or f"gh pr edit 退出码 {edit_rc}"),
                }
            if not pr_url:
                parsed_url, _ = _extract_pr_url_and_number(edit_out)
                pr_url = parsed_url
            return {
                "ok": True,
                "action": "updated",
                "number": pr_num,
                "url": pr_url,
                "headBranch": clean_head,
                "baseBranch": clean_base,
            }

    create_argv = [gh_bin, *create_preview[1:]]
    try:
        create_proc = _invoke_runner(
            create_argv,
            cwd=repo_dir,
            input_text=clean_body,
            runner=runner,
            timeout=30.0,
        )
    except Exception as exc:
        return {
            "ok": False,
            "code": "gh_create_failed",
            "error": _sanitize_error(f"创建 PR 失败: {exc}"),
        }

    create_rc = getattr(create_proc, "returncode", None)
    create_out = _proc_text(getattr(create_proc, "stdout", "")).strip()
    create_err = _proc_text(getattr(create_proc, "stderr", "")).strip()
    if create_rc != 0:
        return {
            "ok": False,
            "code": _classify_gh_error(create_err, create_out, "gh_create_failed"),
            "error": _sanitize_error(create_err or create_out or f"gh pr create 退出码 {create_rc}"),
        }

    pr_url, pr_num = _extract_pr_url_and_number(create_out)
    if not pr_url or pr_num is None:
        return {
            "ok": False,
            "code": "gh_create_parse_failed",
            "error": _sanitize_error(f"无法从 gh pr create 输出解析 PR URL: {create_out}"),
        }
    return {
        "ok": True,
        "action": "created",
        "number": pr_num,
        "url": pr_url,
        "headBranch": clean_head,
        "baseBranch": clean_base,
    }


def run_deduped_pr_review(
    ledger_db: Path | str,
    *,
    repo: str,
    pr_number: int,
    head_sha: str = "",
    fetch_fn: Callable[..., dict[str, Any]] | None = None,
    reviewer_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run a SHA-deduplicated PR review backed by `PrReviewLedger`."""
    try:
        ledger = PrReviewLedger(ledger_db)
    except Exception as exc:
        return {
            "ok": False,
            "code": "invalid_ledger_db",
            "error": _sanitize_error(exc),
        }

    metadata: dict[str, Any]
    resolved_sha = str(head_sha or "").strip().lower()
    if not resolved_sha:
        fetcher = fetch_fn or fetch_pr_metadata
        try:
            fetched = fetcher(repo, pr_number)
        except Exception as exc:
            return {
                "ok": False,
                "code": "fetch_pr_failed",
                "error": _sanitize_error(exc),
            }
        if not isinstance(fetched, dict):
            return {
                "ok": False,
                "code": "invalid_pr_metadata",
                "error": "PR 元数据必须为字典",
            }
        metadata = dict(fetched)
        resolved_sha = str(
            metadata.get("headSha")
            or metadata.get("head_sha")
            or metadata.get("headRefOid")
            or ""
        ).strip().lower()
    else:
        metadata = {
            "repo": repo,
            "prNumber": pr_number,
            "headSha": resolved_sha,
        }

    if not _FULL_SHA_RE.fullmatch(resolved_sha):
        return {
            "ok": False,
            "code": "invalid_head_sha",
            "error": _sanitize_error(f"需要 40 位完整 head_sha，实际收到: {resolved_sha!r}"),
        }

    def _lookup_prev_summary(target_sha: str) -> str:
        try:
            history = ledger.list_pr_history(repo, pr_number, limit=20)
            for item in history:
                if item.get("headSha") == target_sha and item.get("verdict") in _TERMINAL_VERDICTS:
                    return str(item.get("summary") or "")
        except Exception:
            return ""
        return ""

    if reviewer_fn is None:
        try:
            check = ledger.should_review(repo, pr_number, resolved_sha)
        except Exception as exc:
            return {
                "ok": False,
                "deduplicated": False,
                "code": "should_review_failed",
                "sha": resolved_sha,
                "error": _sanitize_error(exc),
            }
        if not check.get("shouldReview") and check.get("reason") == "already_reviewed_sha":
            return {
                "ok": True,
                "deduplicated": True,
                "sha": resolved_sha,
                "verdict": str(check.get("previousVerdict") or ""),
                "summary": _lookup_prev_summary(resolved_sha),
            }
        return {
            "ok": False,
            "deduplicated": False,
            "code": "missing_reviewer",
            "sha": resolved_sha,
            "error": "reviewer_fn 未提供",
        }

    review_id = f"rev-{uuid.uuid4().hex[:12]}"
    try:
        claim = ledger.claim_review(
            repo,
            pr_number,
            resolved_sha,
            review_id=review_id,
        )
    except Exception as exc:
        return {
            "ok": False,
            "code": "claim_failed",
            "error": _sanitize_error(exc),
        }

    if not claim.get("claimed"):
        claimed_sha = str(claim.get("headSha") or resolved_sha)
        prev_verdict = str(claim.get("previousVerdict") or "")
        reason = str(claim.get("reason") or "")
        if reason == "already_reviewed_sha":
            return {
                "ok": True,
                "deduplicated": True,
                "sha": claimed_sha,
                "verdict": prev_verdict,
                "summary": _lookup_prev_summary(claimed_sha),
            }
        return {
            "ok": False,
            "deduplicated": False,
            "code": reason or "claim_rejected",
            "sha": claimed_sha,
            "error": _sanitize_error(f"PR 审校认领未通过: {reason}"),
        }

    claim_gen = claim.get("claimGen")
    claimed_sha = str(claim.get("headSha") or resolved_sha)

    try:
        review_result = reviewer_fn(metadata)
    except Exception as exc:
        err_msg = _sanitize_error(exc)
        _safe_record_review(
            ledger,
            repo,
            pr_number,
            claimed_sha,
            verdict="error",
            summary=err_msg,
            review_id=review_id,
            claim_gen=claim_gen,
        )
        return {
            "ok": False,
            "deduplicated": False,
            "code": "reviewer_failed",
            "sha": claimed_sha,
            "error": err_msg,
        }

    if not isinstance(review_result, dict):
        _safe_record_review(
            ledger,
            repo,
            pr_number,
            claimed_sha,
            verdict="error",
            summary="reviewer_fn 返回值必须为字典",
            review_id=review_id,
            claim_gen=claim_gen,
        )
        return {
            "ok": False,
            "deduplicated": False,
            "code": "invalid_review_result",
            "sha": claimed_sha,
            "error": "reviewer_fn 返回值必须为字典",
        }

    verdict = str(review_result.get("verdict") or "commented").strip()
    if verdict == "error":
        err_msg = _sanitize_error(
            review_result.get("summary") or review_result.get("error") or "reviewer_fn 返回 error"
        )
        _safe_record_review(
            ledger,
            repo,
            pr_number,
            claimed_sha,
            verdict="error",
            summary=err_msg,
            review_id=review_id,
            claim_gen=claim_gen,
        )
        return {
            "ok": False,
            "deduplicated": False,
            "code": "reviewer_error",
            "sha": claimed_sha,
            "error": err_msg,
        }
    if verdict not in _TERMINAL_VERDICTS:
        err_msg = _sanitize_error(f"非法审校结论: {verdict!r}")
        _safe_record_review(
            ledger,
            repo,
            pr_number,
            claimed_sha,
            verdict="error",
            summary=err_msg,
            review_id=review_id,
            claim_gen=claim_gen,
        )
        return {
            "ok": False,
            "deduplicated": False,
            "code": "invalid_verdict",
            "sha": claimed_sha,
            "error": err_msg,
        }

    summary = redact_secrets_only(str(review_result.get("summary") or ""))
    raw_findings = review_result.get("findings")
    findings = _redact_findings_value(raw_findings) if isinstance(raw_findings, list) else []
    reviewer_role = str(
        review_result.get("reviewer_role") or review_result.get("reviewerRole") or ""
    )

    recorded, rec_err = _safe_record_review(
        ledger,
        repo,
        pr_number,
        claimed_sha,
        verdict=verdict,
        reviewer_role=reviewer_role,
        summary=summary,
        findings_count=len(findings),
        review_id=review_id,
        claim_gen=claim_gen,
    )
    if not recorded:
        return {
            "ok": False,
            "deduplicated": False,
            "code": "record_review_failed",
            "sha": claimed_sha,
            "error": rec_err or "record_review 失败",
        }
    return {
        "ok": True,
        "deduplicated": False,
        "sha": claimed_sha,
        "verdict": verdict,
        "summary": summary,
        "findings": findings,
    }
