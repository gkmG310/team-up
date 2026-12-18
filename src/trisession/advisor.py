"""Cross-end read-only technical advisor for original-worker hot micro-repair."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from typing import Any

from teamupd.env_sync import windows_no_window_kwargs

from .dispatch_spec import normalize_exclusive_path, paths_overlap
from .headless_job import run_headless_process
from .readable_diff import redact_secrets_only
from .repo_map import build_repo_map_summary

# Only roles with contract-verified OS/CLI read-only sandboxes may act as read-only advisors.
ADVISOR_PRIORITY = ("codex", "antigravity")
MAX_ADVISOR_DIFF_BYTES = 10_000
MAX_ADVISOR_EXCERPT_BYTES = 12_000
MAX_ADVISOR_SOURCE_FILE_BYTES = 2 * 1024 * 1024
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
        if candidate in ADVISOR_PRIORITY and candidate != failing_role and candidate in available_roles:
            return candidate
    return None


def _safe_contained_file(workspace: Path, raw_rel: str) -> Path | None:
    clean = re.sub(r"^(?:\./)+", "", raw_rel.replace("\\", "/"))
    if not clean or clean.startswith("/") or ":" in clean:
        return None
    parts = clean.split("/")
    if any(p in ("", ".", "..") or p.casefold() == ".git" for p in parts):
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
        root_resolved = workspace.resolve(strict=True)
        if not resolved.is_relative_to(root_resolved) or not resolved.is_file():
            return None
        st = resolved.stat()
        if st.st_nlink != 1 or st.st_size > MAX_ADVISOR_SOURCE_FILE_BYTES:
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
        proc = subprocess.Popen(
            [
                "git", "-C", str(workspace),
                "-c", "core.fsmonitor=false", "-c", "core.hooksPath=",
                "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--unified=3",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            **windows_no_window_kwargs(),
        )
        chunks = bytearray()
        truncated = False
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                if len(chunks) < max_bytes:
                    chunks.extend(chunk[: max_bytes - len(chunks)])
                else:
                    truncated = True
                    break
            if truncated:
                proc.terminate()
            proc.wait(timeout=10)
        finally:
            proc.stdout.close()
        text = redact_secrets_only(chunks.decode("utf-8", errors="replace"))
        return (text + "\n...[diff truncated]") if truncated else text
    except (OSError, subprocess.SubprocessError):
        return ""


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


def _assistant_texts_from_jsonl(text: str, advisor_role: str = "") -> tuple[bool, list[str]]:
    """Extract ONLY final assistant message texts from CLI JSONL output (ignoring tool outputs)."""
    saw_jsonl = False
    assistant_blobs: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        saw_jsonl = True
        if obj.get("verdict") in ("patch_plan", "escalate_execution"):
            assistant_blobs.append(s)
            continue
        ev_type = str(obj.get("type") or obj.get("event") or "").lower()
        # Codex: {"type":"item.completed","item":{"type":"agent_message","text":"..."}}
        item = obj.get("item")
        if isinstance(item, dict) and str(item.get("type") or "").lower() in ("agent_message", "assistant_message", "message"):
            if isinstance(item.get("text"), str) and item["text"].strip():
                assistant_blobs.append(item["text"])
            continue
        # Antigravity: {"event":"result","result":{"response":"..."}} or {"type":"result","result":"..."}
        if ev_type == "result" or (advisor_role == "antigravity" and "result" in obj):
            res = obj.get("result")
            if isinstance(res, dict) and isinstance(res.get("response"), str) and res["response"].strip():
                assistant_blobs.append(res["response"])
            elif isinstance(res, str) and res.strip():
                assistant_blobs.append(res)
            continue
        # Generic assistant message event (explicitly excluding tool_use / tool_result / command_execution)
        if ev_type in ("assistant", "assistant_message", "message") and obj.get("role") in (None, "assistant"):
            for key in ("text", "message", "content"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    assistant_blobs.append(val)
    return saw_jsonl, list(reversed(assistant_blobs))


def parse_advisor_response(
    raw_stdout: bytes,
    *,
    advisor_role: str = "",
    write_paths: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Extract strict JSON advisor verdict from final assistant output only (immune to tool-output hijack)."""
    text = raw_stdout.decode("utf-8", errors="replace")
    saw_jsonl, candidates = _assistant_texts_from_jsonl(text, advisor_role=advisor_role)
    if not saw_jsonl:
        candidates = [text]
    for blob in candidates:
        stripped = blob.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                validated = _validate_advisor_obj(json.loads(stripped), write_paths=write_paths)
                if validated is not None:
                    return validated
            except ValueError:
                pass
        # Scan from last JSON object backward so final assistant verdict wins
        matches = list(re.finditer(r"\{[^{}]*\"verdict\"[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", blob, re.DOTALL))
        for m in reversed(matches):
            try:
                parsed = json.loads(m.group(0))
            except ValueError:
                continue
            validated = _validate_advisor_obj(parsed, write_paths=write_paths)
            if validated is not None:
                return validated
    return None


def _allowed_step_file(raw_file: str, write_paths: Sequence[str]) -> str:
    clean = re.sub(r"^(?:\./)+", "", raw_file.replace("\\", "/").strip())
    if not clean:
        return ""
    try:
        norm = normalize_exclusive_path(clean)
    except ValueError:
        return ""
    if write_paths:
        norm_wps = []
        for wp in write_paths:
            if not isinstance(wp, str) or not wp.strip():
                continue
            try:
                norm_wps.append(normalize_exclusive_path(wp))
            except ValueError:
                continue
        if norm_wps and not any(paths_overlap(norm, wp) for wp in norm_wps):
            return ""
    return norm


def _validate_advisor_obj(obj: Any, *, write_paths: Sequence[str] = ()) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    verdict = obj.get("verdict")
    if verdict not in ("patch_plan", "escalate_execution"):
        return None
    root_cause = redact_secrets_only(str(obj.get("rootCause") or "").strip())[:400]
    verify_hint = redact_secrets_only(str(obj.get("verifyHint") or "").strip())[:300]
    raw_steps = obj.get("steps")
    steps: list[dict[str, str]] = []
    if isinstance(raw_steps, list):
        for item in raw_steps[:8]:
            if isinstance(item, dict):
                raw_f = str(item.get("file") or "").strip()
                f = _allowed_step_file(raw_f, write_paths) if raw_f else ""
                if raw_f and not f:
                    continue  # Drop out-of-scope or traversal file targets
                c = redact_secrets_only(str(item.get("change") or "").strip())[:400]
                if f or c:
                    steps.append({"file": f, "change": c})
            elif isinstance(item, str) and item.strip():
                steps.append({"file": "", "change": redact_secrets_only(item.strip())[:400]})
    if verdict == "patch_plan" and not steps and not root_cause:
        return None
    return {"verdict": verdict, "rootCause": root_cause, "steps": steps, "verifyHint": verify_hint}


def format_advisor_plan_feedback(advisor_role: str, plan: Mapping[str, Any]) -> str:
    """Format a validated advisor technical plan into bounded, secret-redacted advisory feedback."""
    lines = [f"[ADVISOR_TECHNICAL_PLAN from={advisor_role} (read-only consultation; stay within approved writePaths)]"]
    if plan.get("rootCause"):
        lines.append("RootCause: " + redact_secrets_only(str(plan["rootCause"])))
    for idx, step in enumerate(plan.get("steps") or (), 1):
        prefix = f"{idx}. [{step['file']}] " if step.get("file") else f"{idx}. "
        lines.append(prefix + redact_secrets_only(str(step.get("change") or "")))
    if plan.get("verifyHint"):
        lines.append("VerifyHint: " + redact_secrets_only(str(plan["verifyHint"])))
    text = "\n".join(lines)
    if len(text) > MAX_ADVISOR_PLAN_CHARS:
        text = text[: MAX_ADVISOR_PLAN_CHARS - 3].rstrip() + "..."
    return text


def advisor_command(advisor_role: str, executable: Path, advisor_dir: Path) -> list[str]:
    """Build a strict OS/CLI-enforced read-only single-turn invocation operating ONLY inside advisor_dir."""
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
    raise ValueError(f"advisor_readonly_unsupported:{advisor_role}")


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
            use_default_desktop=advisor_role == "codex",
        )
    elapsed = round(time.monotonic() - started, 2)
    write_paths = list(run.get("writePaths") or ())
    parsed = (
        parse_advisor_response(res.stdout, advisor_role=advisor_role, write_paths=write_paths)
        if res.status == "exited" and res.exit_code == 0 else None
    )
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
