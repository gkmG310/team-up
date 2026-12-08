"""Cross-end read-only technical advisor for original-worker hot micro-repair."""
from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from typing import Any

from .headless_job import run_headless_process
from .readable_diff import redact_secrets_only
from .repo_map import build_repo_map_summary

ADVISOR_PRIORITY = ("codex", "antigravity", "kimicode")
MAX_ADVISOR_DIFF_BYTES = 10_000
MAX_ADVISOR_EXCERPT_BYTES = 12_000
MAX_ADVISOR_PLAN_CHARS = 1_800
_TRACE_FILE_RE = re.compile(
    r'(?:File "(?:<repo>[\\/])?([^"\r\n]+)", line (\d+))|'
    r'(?:(?:^|\s)(?:<repo>[\\/])?([A-Za-z0-9_./\\-]+\.(?:py|ts|tsx|js|jsx|cjs|mjs))[:(](\d+))',
    re.MULTILINE,
)


def select_advisor_role(
    failing_role: str,
    available_roles: Mapping[str, Any],
    *,
    priority: tuple[str, ...] = ADVISOR_PRIORITY,
) -> str | None:
    """Pick the strongest available read-only advisor role distinct from the failing worker."""
    for candidate in priority:
        if candidate != failing_role and candidate != "dsh" and candidate in available_roles:
            return candidate
    return None


def _safe_contained_file(workspace: Path, raw_rel: str) -> Path | None:
    clean = raw_rel.replace("\\", "/").lstrip("./")
    if not clean or clean.startswith("/") or ".." in clean.split("/") or ":" in clean:
        return None
    cand = workspace / clean
    cursor = workspace
    try:
        for part in cand.relative_to(workspace).parts:
            cursor /= part
            info = cursor.lstat()
            if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400):
                return None
        resolved = cand.resolve(strict=True)
        if not resolved.is_relative_to(workspace.resolve(strict=True)) or not resolved.is_file():
            return None
        return resolved
    except OSError:
        return None


def extract_traceback_excerpts(
    workspace: Path,
    failure_text: str,
    *,
    max_files: int = 3,
    max_total_bytes: int = MAX_ADVISOR_EXCERPT_BYTES,
    radius: int = 20,
) -> list[tuple[str, str]]:
    """Extract bounded, secret-redacted read-only source slices referenced by verifyFailure."""
    seen: set[str] = set()
    excerpts: list[tuple[str, str]] = []
    budget = max_total_bytes
    for match in _TRACE_FILE_RE.finditer(failure_text or ""):
        rel = match.group(1) or match.group(3) or ""
        line_str = match.group(2) or match.group(4) or "1"
        target = _safe_contained_file(workspace, rel)
        if target is None:
            continue
        rel_norm = target.relative_to(workspace.resolve(strict=True)).as_posix()
        if rel_norm in seen:
            continue
        seen.add(rel_norm)
        try:
            line_no = max(1, int(line_str))
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        except (OSError, ValueError):
            continue
        start = max(1, line_no - radius)
        end = min(len(lines), line_no + radius)
        snippet = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1))
        snippet = redact_secrets_only(snippet)
        encoded = snippet.encode("utf-8")
        if len(encoded) > budget:
            snippet = encoded[: max(0, budget)].decode("utf-8", errors="ignore")
        if snippet:
            excerpts.append((f"{rel_norm}:L{start}-L{end}", snippet))
            budget -= len(snippet.encode("utf-8"))
        if len(excerpts) >= max_files or budget <= 256:
            break
    return excerpts


def _worktree_diff_excerpt(workspace: Path, *, max_bytes: int = MAX_ADVISOR_DIFF_BYTES) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(workspace), "diff", "--no-color", "--unified=3"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        text = redact_secrets_only(res.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return ""
    raw = text.encode("utf-8")
    if len(raw) > max_bytes:
        return raw[:max_bytes].decode("utf-8", errors="ignore") + "\n...[diff truncated]"
    return text


def build_advisor_brief(
    workspace: Path,
    run: Mapping[str, Any],
    verify_failure: Mapping[str, Any],
) -> str:
    """Assemble a bounded read-only diagnostic brief stored in the advisor's isolated temp directory."""
    title = str(run.get("title") or "")
    scope = str(run.get("scope") or "")
    write_paths = list(run.get("writePaths") or ())
    fail_name = str(verify_failure.get("checkName") or "verify")
    fail_code = verify_failure.get("exitCode")
    fail_preview = redact_secrets_only(str(verify_failure.get("outputPreview") or ""))
    diff_text = _worktree_diff_excerpt(workspace)
    excerpts = extract_traceback_excerpts(workspace, fail_preview)
    repo_map = build_repo_map_summary(workspace, write_paths, max_chars=2000)

    parts = [
        "# Team Up Read-Only Technical Advisor Brief",
        f"- Title: {title}",
        f"- Scope: {scope}",
        f"- Allowed Write Paths: {json.dumps(write_paths, ensure_ascii=False)}",
        f"- Failing Check: {fail_name} (exitCode={fail_code})",
        "",
        "## Verification Failure Output",
        "```text",
        fail_preview,
        "```",
    ]
    if repo_map:
        parts.extend(["", "## Repository Map", repo_map])
    if diff_text:
        parts.extend(["", "## Current Worker Git Diff", "```diff", diff_text, "```"])
    if excerpts:
        parts.append("\n## Referenced Source Excerpts")
        for label, snippet in excerpts:
            parts.extend([f"### {label}", "```", snippet, "```"])
    return "\n".join(parts)


def parse_advisor_response(raw_stdout: bytes) -> dict[str, Any] | None:
    """Extract strict JSON advisor verdict from CLI stdout (plain or JSONL stream)."""
    text = raw_stdout.decode("utf-8", errors="replace")
    candidates: list[str] = []
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not s:
            continue
        if s.startswith("{"):
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, dict):
                if obj.get("verdict") in ("patch_plan", "escalate_execution"):
                    return _validate_advisor_obj(obj)
                for key in ("text", "message", "content", "output", "result"):
                    val = obj.get(key)
                    if isinstance(val, str) and "verdict" in val:
                        candidates.append(val)
                    elif isinstance(val, dict):
                        for sub in ("text", "content", "message"):
                            sv = val.get(sub)
                            if isinstance(sv, str) and "verdict" in sv:
                                candidates.append(sv)
    candidates.append(text)
    for blob in candidates:
        for m in re.finditer(r"\{[^{}]*\"verdict\"[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", blob, re.DOTALL):
            try:
                parsed = json.loads(m.group(0))
            except ValueError:
                continue
            validated = _validate_advisor_obj(parsed)
            if validated is not None:
                return validated
    return None


def _validate_advisor_obj(obj: Any) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    verdict = obj.get("verdict")
    if verdict not in ("patch_plan", "escalate_execution"):
        return None
    root_cause = str(obj.get("rootCause") or "").strip()[:400]
    verify_hint = str(obj.get("verifyHint") or "").strip()[:300]
    raw_steps = obj.get("steps")
    steps: list[dict[str, str]] = []
    if isinstance(raw_steps, list):
        for item in raw_steps[:8]:
            if isinstance(item, dict):
                f = str(item.get("file") or "").strip()[:160]
                c = str(item.get("change") or "").strip()[:400]
                if f or c:
                    steps.append({"file": f, "change": c})
            elif isinstance(item, str) and item.strip():
                steps.append({"file": "", "change": item.strip()[:400]})
    if verdict == "patch_plan" and not steps and not root_cause:
        return None
    return {"verdict": verdict, "rootCause": root_cause, "steps": steps, "verifyHint": verify_hint}


def format_advisor_plan_feedback(advisor_role: str, plan: Mapping[str, Any]) -> str:
    """Format a validated advisor technical plan into bounded advisory feedback for the original worker."""
    lines = [f"[ADVISOR_TECHNICAL_PLAN from={advisor_role} (read-only consultation; stay within approved writePaths)]"]
    if plan.get("rootCause"):
        lines.append("RootCause: " + str(plan["rootCause"]))
    for idx, step in enumerate(plan.get("steps") or (), 1):
        prefix = f"{idx}. [{step['file']}] " if step.get("file") else f"{idx}. "
        lines.append(prefix + str(step.get("change") or ""))
    if plan.get("verifyHint"):
        lines.append("VerifyHint: " + str(plan["verifyHint"]))
    text = "\n".join(lines)
    if len(text) > MAX_ADVISOR_PLAN_CHARS:
        text = text[: MAX_ADVISOR_PLAN_CHARS - 3].rstrip() + "..."
    return text


def advisor_command(advisor_role: str, executable: Path, advisor_dir: Path) -> list[str]:
    """Build a strict read-only single-turn CLI invocation operating ONLY inside advisor_dir."""
    prompt = (
        "Read advisor-brief.md in this directory. Do NOT modify any files. "
        "Diagnose the verification failure and reply with ONLY one JSON object: "
        '{"verdict":"patch_plan"|"escalate_execution","rootCause":"...","steps":[{"file":"...","change":"..."}],"verifyHint":"..."}.'
    )
    if advisor_role == "codex":
        return [
            str(executable), "exec", "--json", "-s", "read-only", "--ephemeral", "--skip-git-repo-check",
            "-c", 'windows.sandbox="mxc"', "-c", 'approval_policy="never"', "-c", "notify=[]",
            "-C", str(advisor_dir), prompt,
        ]
    if advisor_role == "antigravity":
        return [
            str(executable), "--print", prompt, "--mode", "plan", "--sandbox",
            "--disable-slash-commands", "--output-format", "stream-json",
            "--add-dir", str(advisor_dir),
        ]
    return [
        str(executable), "--prompt", prompt, "--output-format", "stream-json",
        "--add-dir", str(advisor_dir),
    ]


def consult_read_only_advisor(
    *,
    advisor_role: str,
    advisor_cli: Path,
    workspace: Path,
    run: Mapping[str, Any],
    verify_failure: Mapping[str, Any],
    env: Mapping[str, str],
    timeout_sec: float = 60.0,
    cancelled=None,
) -> dict[str, Any]:
    """Run one bounded, read-only technical consultation in an isolated temp dir (never touching workspace)."""
    started = time.monotonic()
    brief = build_advisor_brief(workspace, run, verify_failure)
    with tempfile.TemporaryDirectory(prefix="teamup-advisor-", ignore_cleanup_errors=True) as raw_dir:
        advisor_dir = Path(raw_dir)
        (advisor_dir / "advisor-brief.md").write_text(brief, encoding="utf-8")
        argv = advisor_command(advisor_role, advisor_cli, advisor_dir)
        res = run_headless_process(
            argv, advisor_dir, timeout=max(10.0, min(90.0, float(timeout_sec))),
            output_limit=4 * 1024 * 1024, cancelled=cancelled, env=env,
        )
    elapsed = round(time.monotonic() - started, 2)
    parsed = parse_advisor_response(res.stdout) if res.status == "exited" and res.exit_code == 0 else None
    if parsed is None:
        return {"ok": False, "advisorRole": advisor_role, "verdict": "unavailable", "elapsedSec": elapsed}
    return {
        "ok": True,
        "advisorRole": advisor_role,
        "verdict": parsed["verdict"],
        "plan": parsed,
        "feedback": format_advisor_plan_feedback(advisor_role, parsed) if parsed["verdict"] == "patch_plan" else "",
        "elapsedSec": elapsed,
    }
