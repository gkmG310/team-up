"""Universal CLI (`gweb`) reusing Team Up daemon & Remote MCP gateway for `geminiweb` consult/review."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid


DEFAULT_GATEWAY_URL = "http://127.0.0.1:8767"
DEFAULT_TIMEOUT = 600
MAX_ATTACH_FILES = 8
MAX_FILE_BYTES = 512 * 1024
MAX_SUMMARY_CHARS = 3000
MAX_GOAL_CHARS = 8000
GWEB_JOBS_DIRNAME = ".gweb-jobs"
TEAMUP_CLI_PATH = Path(__file__).resolve().parent / "teamup_cli.py"

_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


class GwebError(Exception):
    """Structured CLI error with machine-readable code and non-zero exit code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        exit_code: int = 1,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.exit_code = exit_code


def _win_no_window_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return bool(stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & 0x400))


def _parse_last_json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    return None


def run_teamup_cli(args: list[str], *, timeout: float = 120.0) -> dict[str, Any]:
    """Invoke local `scripts/teamup_cli.py` and return parsed JSON payload."""
    cmd = [sys.executable, str(TEAMUP_CLI_PATH), *args]
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=no_win,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "code": "teamup_cli_timeout",
            "error": f"teamup_cli.py timed out after {timeout}s",
        }
    except OSError as exc:
        return {
            "ok": False,
            "code": "teamup_cli_exec_error",
            "error": f"Failed to execute teamup_cli.py: {exc}",
        }

    parsed = _parse_last_json_object(proc.stdout or "")
    if parsed is None:
        detail = (proc.stderr or proc.stdout or "").strip()
        return {
            "ok": False,
            "code": "teamup_cli_invalid_json",
            "error": detail or f"teamup_cli.py exited with status {proc.returncode}",
            "returncode": proc.returncode,
        }
    if "ok" not in parsed:
        parsed["ok"] = proc.returncode == 0
    return parsed


def probe_gateway_health(gateway_url: str, *, timeout: float = 2.0) -> dict[str, Any]:
    """Probe `<gateway_url>/healthz` with a short bounded timeout."""
    base = str(gateway_url or DEFAULT_GATEWAY_URL).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {
            "ok": False,
            "url": f"{base}/healthz",
            "code": "invalid_gateway_url",
            "error": f"Invalid gateway URL: {gateway_url}",
        }
    health_url = f"{base}/healthz"
    req = urllib.request.Request(health_url, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read(64 * 1024).decode("utf-8", errors="replace")
            body: Any = _parse_last_json_object(raw)
            if body is None:
                body = raw.strip()
            return {
                "ok": 200 <= int(status) < 300,
                "url": health_url,
                "status": int(status),
                "payload": body,
            }
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "url": health_url,
            "status": int(exc.code),
            "code": "gateway_http_error",
            "error": f"HTTP {exc.code}: {exc.reason}",
        }
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {
            "ok": False,
            "url": health_url,
            "code": "gateway_unreachable",
            "error": str(exc),
        }


def resolve_inbox_dir() -> Path:
    """Resolve default inbox workspace directory for repo-less `gweb ask`."""
    override = str(os.environ.get("GWEB_INBOX_DIR") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    data_dir = str(os.environ.get("TEAMUP_DATA_DIR") or "").strip()
    if data_dir:
        return (Path(data_dir).expanduser() / "gweb-inbox").resolve()
    if os.name == "nt":
        local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
        if local_app:
            return (Path(local_app) / "TeamUp" / "gweb-inbox").resolve()
    return (Path.home() / ".teamup" / "gweb-inbox").resolve()


def _run_git(cwd: Path, git_args: list[str], *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    try:
        return subprocess.run(
            ["git", *git_args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=no_win,
        )
    except subprocess.TimeoutExpired as exc:
        raise GwebError("git_timeout", f"git {' '.join(git_args)} timed out") from exc
    except OSError as exc:
        raise GwebError("git_unavailable", f"Failed to execute git: {exc}") from exc


def ensure_inbox_repo(inbox_dir: Path) -> Path:
    """Ensure `inbox_dir` exists and is initialized as a lightweight single-commit Git repo."""
    inbox_dir = inbox_dir.expanduser().resolve()
    inbox_dir.mkdir(parents=True, exist_ok=True)
    if (inbox_dir / ".git").exists():
        head_chk = _run_git(inbox_dir, ["rev-parse", "--verify", "HEAD"])
        if head_chk.returncode == 0:
            return inbox_dir
    else:
        init_res = _run_git(inbox_dir, ["init"])
        if init_res.returncode != 0:
            raise GwebError("inbox_git_init_failed", (init_res.stderr or init_res.stdout or "git init failed").strip())

    readme = inbox_dir / "README.md"
    if not readme.exists():
        readme.write_text("# gweb-inbox\n\nTemporary workspace for gweb CLI consult jobs.\n", encoding="utf-8", newline="\n")
    gitignore = inbox_dir / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(f"{GWEB_JOBS_DIRNAME}/\n", encoding="utf-8", newline="\n")

    add_res = _run_git(inbox_dir, ["add", "README.md", ".gitignore"])
    if add_res.returncode != 0:
        raise GwebError("inbox_git_add_failed", (add_res.stderr or add_res.stdout or "git add failed").strip())

    commit_res = _run_git(
        inbox_dir,
        ["-c", "user.name=gweb", "-c", "user.email=gweb@local", "commit", "-m", "init gweb-inbox"],
    )
    if commit_res.returncode != 0:
        raise GwebError(
            "inbox_git_commit_failed",
            (commit_res.stderr or commit_res.stdout or "git commit failed").strip(),
        )
    return inbox_dir


def _norm_ws_key(path_str: str) -> str:
    try:
        resolved = str(Path(path_str).expanduser().resolve())
    except OSError:
        resolved = str(path_str)
    return os.path.normcase(os.path.normpath(resolved))


def find_or_create_project(workspace: Path, *, preferred_name: str | None = None) -> tuple[str, bool]:
    """Find an existing Team Up project for `workspace`, or create one. Returns `(project_id, created)`."""
    ws_resolved = workspace.expanduser().resolve()
    ws_key = _norm_ws_key(str(ws_resolved))

    listed = run_teamup_cli(["projects", "list"])
    if listed.get("ok") is not True:
        raise GwebError(
            str(listed.get("code") or "projects_list_failed"),
            str(listed.get("error") or "Failed to list Team Up projects"),
            details={"response": listed},
        )

    projects = listed.get("projects")
    if not isinstance(projects, list):
        projects = listed.get("items") if isinstance(listed.get("items"), list) else []

    for proj in projects:
        if not isinstance(proj, dict):
            continue
        if proj.get("archived") or proj.get("deleted"):
            continue
        p_ws = str(proj.get("workspace_path") or proj.get("workspacePath") or "").strip()
        if p_ws and _norm_ws_key(p_ws) == ws_key:
            pid = str(proj.get("project_id") or proj.get("id") or "").strip()
            if pid:
                return pid, False

    name = (preferred_name or ws_resolved.name or "gweb-project").strip() or "gweb-project"
    created = run_teamup_cli(["projects", "create", "--name", name, "--workspace", str(ws_resolved)])
    if created.get("ok") is not True:
        raise GwebError(
            str(created.get("code") or "project_create_failed"),
            str(created.get("error") or f"Failed to create Team Up project '{name}'"),
            details={"response": created},
        )

    proj_obj = created.get("project") if isinstance(created.get("project"), dict) else created
    pid = str(proj_obj.get("project_id") or proj_obj.get("id") or "").strip()
    if not pid:
        raise GwebError(
            "project_id_missing",
            "Team Up project creation succeeded but did not return a project_id",
            details={"response": created},
        )
    return pid, True


def _sanitize_staged_filename(name: str, index: int) -> str:
    base = Path(name).name.strip()
    if not base or base in (".", "..") or "/" in base or "\\" in base or "\x00" in base:
        raise GwebError("invalid_attach_filename", f"Invalid attachment filename: {name}")
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    stem = cleaned.split(".")[0].upper()
    if not cleaned or cleaned in (".", "..") or stem in _WIN_RESERVED_NAMES:
        cleaned = f"file_{index:02d}.txt"
    return f"{index:02d}_{cleaned}"


def _has_symlink_hop(path: Path, stop_at: Path) -> bool:
    cur = path
    while True:
        if _is_reparse_or_symlink(cur):
            return True
        if cur == stop_at or cur.parent == cur:
            break
        cur = cur.parent
    return False


def _validate_and_read_utf8_file(raw_path: str) -> tuple[Path, bytes]:
    raw_str = str(raw_path or "")
    if "\x00" in raw_str:
        raise GwebError("invalid_attach_filename", f"Invalid attachment path: {raw_path}")
    p = Path(raw_str).expanduser()
    if ".." in p.parts:
        raise GwebError("invalid_attach_filename", f"Parent traversal '..' is not allowed: {raw_path}")
    abs_p = Path(os.path.abspath(str(p)))
    for anc in (abs_p, *abs_p.parents):
        if anc == anc.parent:
            break
        if _is_reparse_or_symlink(anc):
            if (
                anc != abs_p
                and sys.platform == "darwin"
                and anc.as_posix() in ("/var", "/tmp", "/etc")
            ):
                try:
                    if getattr(anc.lstat(), "st_uid", -1) == 0:
                        continue
                except OSError:
                    pass
            raise GwebError("symlink_not_allowed", f"Symbolic links are not allowed: {raw_path}")
    try:
        st = abs_p.lstat()
    except OSError as exc:
        raise GwebError("file_not_found", f"Attachment file not accessible: {raw_path} ({exc})") from exc

    if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & 0x400):
        raise GwebError("symlink_not_allowed", f"Symbolic links are not allowed: {raw_path}")
    if not stat.S_ISREG(st.st_mode):
        raise GwebError("not_a_regular_file", f"Attachment must be a regular file: {raw_path}")
    if st.st_size > MAX_FILE_BYTES:
        raise GwebError(
            "file_too_large",
            f"Attachment exceeds {MAX_FILE_BYTES} bytes (512 KiB): {raw_path} ({st.st_size} bytes)",
        )

    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(abs_p), open_flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise GwebError("not_a_regular_file", f"Attachment must be a regular file: {raw_path}")
            if fst.st_size > MAX_FILE_BYTES:
                raise GwebError(
                    "file_too_large",
                    f"Attachment exceeds {MAX_FILE_BYTES} bytes (512 KiB): {raw_path} ({fst.st_size} bytes)",
                )
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                data = fh.read(MAX_FILE_BYTES + 1)
        finally:
            if fd >= 0:
                os.close(fd)
    except GwebError:
        raise
    except OSError as exc:
        raise GwebError("file_unreadable", f"Failed to read attachment: {raw_path} ({exc})") from exc

    if len(data) > MAX_FILE_BYTES:
        raise GwebError(
            "file_too_large",
            f"Attachment exceeds {MAX_FILE_BYTES} bytes (512 KiB): {raw_path}",
        )
    if b"\x00" in data:
        raise GwebError("binary_file_not_allowed", f"Binary file is not allowed: {raw_path}")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GwebError("file_not_utf8", f"Attachment is not valid UTF-8: {raw_path}") from exc

    return abs_p, data


def prepare_attached_files(
    file_paths: list[str],
    workspace: Path,
) -> tuple[list[str], Path | None]:
    """Validate up to 8 UTF-8 files (<=512 KiB, non-symlink).

    Files already inside `workspace` are referenced by relative path directly;
    external files are safely copied into `<workspace>/.gweb-jobs/<job_id>/`.
    Returns `(workspace_relative_paths, staged_job_dir_or_None)`.
    """
    if not file_paths:
        return [], None
    if len(file_paths) > MAX_ATTACH_FILES:
        raise GwebError(
            "too_many_files",
            f"At most {MAX_ATTACH_FILES} files may be attached (got {len(file_paths)})",
        )

    ws_root = workspace.expanduser().resolve()
    rel_paths: list[str] = []
    job_dir: Path | None = None

    try:
        for idx, raw_path in enumerate(file_paths, start=1):
            src_path, data = _validate_and_read_utf8_file(raw_path)
            src_resolved = src_path.resolve()

            inside_ws = False
            try:
                rel = src_resolved.relative_to(ws_root)
                inside_ws = True
            except ValueError:
                rel = None

            if inside_ws and rel is not None:
                candidate_in_ws = ws_root / rel
                if _has_symlink_hop(candidate_in_ws, ws_root):
                    raise GwebError("symlink_not_allowed", f"Path contains symbolic link: {raw_path}")
                rel_paths.append(rel.as_posix())
                continue

            if job_dir is None:
                jobs_root = ws_root / GWEB_JOBS_DIRNAME
                if jobs_root.exists() and _is_reparse_or_symlink(jobs_root):
                    raise GwebError("unsafe_staging_dir", f"Staging directory is a symlink: {jobs_root}")
                jobs_root.mkdir(parents=True, exist_ok=True)
                if not jobs_root.resolve().is_relative_to(ws_root):
                    raise GwebError("unsafe_staging_dir", "Staging directory escapes workspace")
                job_id = uuid.uuid4().hex[:12]
                candidate_job_dir = jobs_root / job_id
                candidate_job_dir.mkdir(parents=True, exist_ok=False)
                if _is_reparse_or_symlink(candidate_job_dir) or not candidate_job_dir.resolve().is_relative_to(ws_root):
                    raise GwebError("unsafe_staging_dir", "Job staging directory escapes workspace")
                job_dir = candidate_job_dir

            staged_name = _sanitize_staged_filename(src_path.name, idx)
            dest = job_dir / staged_name
            dest_resolved = dest.resolve(strict=False)
            if not dest_resolved.is_relative_to(job_dir.resolve()):
                raise GwebError("unsafe_staging_path", f"Staged file path escapes job directory: {staged_name}")
            if _is_reparse_or_symlink(dest):
                raise GwebError("symlink_not_allowed", f"Staged target is a symlink: {dest}")
            dest.write_bytes(data)
            rel_paths.append(dest_resolved.relative_to(ws_root).as_posix())
    except Exception:
        cleanup_job_dir(job_dir, ws_root)
        raise

    return rel_paths, job_dir


def cleanup_job_dir(job_dir: Path | None, workspace: Path) -> None:
    """Safely remove temporary `.gweb-jobs/<job_id>` directory inside `workspace`."""
    if job_dir is None:
        return
    try:
        ws_root = workspace.expanduser().resolve()
        jobs_root = (ws_root / GWEB_JOBS_DIRNAME).resolve()
        if _is_reparse_or_symlink(job_dir):
            return
        resolved_job = job_dir.resolve()
        if resolved_job != jobs_root and resolved_job.is_relative_to(jobs_root):
            shutil.rmtree(resolved_job, ignore_errors=True)
    except OSError:
        pass


def load_prompt(
    prompt_arg: str | None,
    prompt_file: str | None,
    *,
    allow_empty: bool = False,
) -> str:
    """Read prompt from positional arg, `--prompt-file`, or piped stdin."""
    if prompt_arg is not None and prompt_file is not None:
        raise GwebError("conflicting_prompt_sources", "Specify either PROMPT or --prompt-file, not both")

    if prompt_file is not None:
        _, raw = _validate_and_read_utf8_file(prompt_file)
        text = raw.decode("utf-8").strip()
    elif prompt_arg is not None:
        text = prompt_arg.strip()
    elif not sys.stdin.isatty():
        text = sys.stdin.read().strip()
    else:
        text = ""

    if not text and not allow_empty:
        raise GwebError("empty_prompt", "Prompt is required via argument, --prompt-file, or stdin")
    return text


def extract_conclusion(status_payload: dict[str, Any]) -> str:
    """Extract final conclusion text from `teamup_cli.py task status` JSON."""
    conclusions = status_payload.get("conclusions")
    if not isinstance(conclusions, list):
        task_obj = status_payload.get("task")
        if isinstance(task_obj, dict) and isinstance(task_obj.get("conclusions"), list):
            conclusions = task_obj["conclusions"]
    if isinstance(conclusions, list) and conclusions:
        first = conclusions[0]
        if isinstance(first, dict):
            for key in ("conclusion", "summary", "body", "text"):
                val = first.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        elif isinstance(first, str) and first.strip():
            return first.strip()

    cards: list[Any] = []
    if isinstance(status_payload.get("cards"), list):
        cards = status_payload["cards"]
    elif isinstance(status_payload.get("task"), dict):
        task_obj = status_payload["task"]
        if isinstance(task_obj.get("cards"), list):
            cards = task_obj["cards"]
        elif isinstance(task_obj.get("dispatchPool"), dict) and isinstance(task_obj["dispatchPool"].get("cards"), list):
            cards = task_obj["dispatchPool"]["cards"]

    if cards and isinstance(cards[0], dict):
        delivery = cards[0].get("delivery")
        if isinstance(delivery, dict):
            for key in ("deliverySummary", "summary", "conclusion"):
                val = delivery.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        for key in ("deliverySummary", "summary"):
            val = cards[0].get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def build_consult_spec(
    *,
    title: str,
    prompt: str,
    timeout: int,
    card_id: str = "gweb-consult",
    scope: str = "只读分析/审查，禁止修改工作区文件。",
) -> dict[str, Any]:
    clean_title = (title.strip() or "gweb consult")[:160]
    clean_prompt = prompt.strip()
    return {
        "title": clean_title,
        "goal": clean_prompt[:MAX_GOAL_CHARS],
        "scope": scope[:MAX_GOAL_CHARS],
        "artifactType": "consult",
        "cards": [
            {
                "cardId": card_id,
                "title": clean_title,
                "eligibleRoles": ["geminiweb"],
                "paths": [],
                "summary": clean_prompt[:MAX_SUMMARY_CHARS],
                "timeoutSeconds": max(300, min(2700, int(timeout))),
            }
        ],
    }


def _dispatch_wait_and_collect(
    *,
    project_id: str,
    spec: dict[str, Any],
    timeout: int,
    no_wait: bool,
    keep_open: bool,
    attached_files: list[str],
) -> dict[str, Any]:
    spec_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            prefix="gweb-spec-",
            suffix=".json",
            encoding="utf-8",
            newline="\n",
            delete=False,
        ) as tmp:
            spec_path = Path(tmp.name)
            json.dump(spec, tmp, ensure_ascii=False, indent=2)
            tmp.write("\n")

        dispatch_resp = run_teamup_cli(
            [
                "dispatch",
                "--project",
                project_id,
                "--approval-mode",
                "auto",
                "--spec-file",
                str(spec_path),
            ],
            timeout=120.0,
        )
    finally:
        if spec_path is not None:
            try:
                spec_path.unlink(missing_ok=True)
            except OSError:
                pass

    if dispatch_resp.get("ok") is not True:
        raise GwebError(
            str(dispatch_resp.get("code") or "dispatch_failed"),
            str(dispatch_resp.get("error") or "Failed to dispatch consult task"),
            details={"projectId": project_id, "dispatch": dispatch_resp},
        )

    task_ref = str(dispatch_resp.get("taskRef") or dispatch_resp.get("requestId") or "").strip()
    if not task_ref:
        raise GwebError(
            "task_ref_missing",
            "Dispatch succeeded but returned no taskRef",
            details={"projectId": project_id, "dispatch": dispatch_resp},
        )

    if no_wait:
        return {
            "ok": True,
            "taskRef": task_ref,
            "projectId": project_id,
            "waited": False,
            "accepted": False,
            "files": attached_files,
            "conclusion": "",
            "dispatch": dispatch_resp,
        }

    wait_resp = run_teamup_cli(
        [
            "wait",
            "--task",
            task_ref,
            "--until",
            "collect_ready",
            "--timeout",
            str(int(timeout)),
        ],
        timeout=float(timeout) + 30.0,
    )
    if wait_resp.get("ok") is not True:
        raise GwebError(
            str(wait_resp.get("code") or "wait_failed"),
            str(wait_resp.get("error") or f"Waiting for {task_ref} failed (event={wait_resp.get('event')})"),
            details={"taskRef": task_ref, "projectId": project_id, "wait": wait_resp},
        )

    resolved_ref = str(wait_resp.get("taskRef") or task_ref).strip() or task_ref
    status_resp = run_teamup_cli(["task", "status", "--task", resolved_ref], timeout=60.0)
    if status_resp.get("ok") is not True:
        raise GwebError(
            str(status_resp.get("code") or "task_status_failed"),
            str(status_resp.get("error") or f"Failed to fetch status for {resolved_ref}"),
            details={"taskRef": resolved_ref, "projectId": project_id, "status": status_resp},
        )

    conclusion = extract_conclusion(status_resp)
    accepted = False
    accept_resp: dict[str, Any] | None = None
    if not keep_open and resolved_ref.startswith("TASK-"):
        accept_resp = run_teamup_cli(["task", "accept", "--task", resolved_ref], timeout=60.0)
        if accept_resp.get("ok") is not True:
            raise GwebError(
                str(accept_resp.get("code") or "task_accept_failed"),
                str(accept_resp.get("error") or f"Failed to accept {resolved_ref}"),
                details={
                    "taskRef": resolved_ref,
                    "projectId": project_id,
                    "conclusion": conclusion,
                    "accept": accept_resp,
                },
            )
        accepted = True

    return {
        "ok": True,
        "taskRef": resolved_ref,
        "projectId": project_id,
        "waited": True,
        "accepted": accepted,
        "files": attached_files,
        "conclusion": conclusion,
    }


def cmd_status(args: argparse.Namespace) -> int:
    daemon = run_teamup_cli(["status"], timeout=30.0)
    gateway = probe_gateway_health(args.gateway_url, timeout=2.0)

    cli_map = daemon.get("cli") if isinstance(daemon.get("cli"), dict) else {}
    geminiweb_info = cli_map.get("geminiweb")
    daemon_ok = daemon.get("ok") is True and daemon.get("servicesOk") is not False
    gateway_ok = gateway.get("ok") is True
    overall_ok = daemon_ok and gateway_ok

    payload = {
        "ok": overall_ok,
        "daemonOk": daemon_ok,
        "gatewayOk": gateway_ok,
        "deploymentId": daemon.get("deploymentId"),
        "approvalPolicy": daemon.get("approvalPolicy"),
        "controlRole": daemon.get("controlRole"),
        "geminiweb": geminiweb_info,
        "gateway": gateway,
    }
    if not daemon_ok:
        payload["daemonError"] = daemon.get("error") or daemon.get("code") or "daemon_unavailable"

    if args.json:
        _emit_json(payload)
    else:
        daemon_state = "OK" if daemon_ok else f"ERROR ({payload.get('daemonError')})"
        gw_state = f"OK ({gateway.get('url')})" if gateway_ok else f"OFFLINE ({gateway.get('error')})"
        gweb_summary = json.dumps(geminiweb_info, ensure_ascii=False) if geminiweb_info is not None else "unknown"
        lines = [
            f"Team Up Daemon: {daemon_state}",
            f"cli.geminiweb:  {gweb_summary}",
            f"Remote Gateway: {gw_state}",
        ]
        _emit_text("\n".join(lines))
    return 0 if overall_ok else 1


def cmd_ask(args: argparse.Namespace) -> int:
    if args.timeout < 1 or args.timeout > 3600:
        raise GwebError("invalid_timeout", "--timeout must be between 1 and 3600 seconds")

    prompt = load_prompt(args.prompt, args.prompt_file, allow_empty=False)

    if args.repo:
        workspace = Path(args.repo).expanduser().resolve()
        if not workspace.is_dir():
            raise GwebError("invalid_repo", f"Repository directory does not exist: {args.repo}")
        preferred_name = None
    else:
        workspace = ensure_inbox_repo(resolve_inbox_dir())
        preferred_name = "gweb-inbox"

    project_id, _ = find_or_create_project(workspace, preferred_name=preferred_name)

    job_dir: Path | None = None
    keep_staged_for_async = False
    try:
        rel_files, job_dir = prepare_attached_files(list(args.file or []), workspace)
        full_prompt = prompt
        if rel_files:
            file_lines = "\n".join(f"- {p}" for p in rel_files)
            full_prompt = f"[附带工作区参考文件（只读）]\n{file_lines}\n\n{prompt}"

        title = args.title or f"gweb ask: {prompt.splitlines()[0][:60]}"
        spec = build_consult_spec(
            title=title,
            prompt=full_prompt,
            timeout=args.timeout,
            card_id="gweb-ask",
        )
        result = _dispatch_wait_and_collect(
            project_id=project_id,
            spec=spec,
            timeout=args.timeout,
            no_wait=bool(args.no_wait),
            keep_open=bool(args.keep_open),
            attached_files=rel_files,
        )
        if args.no_wait and job_dir is not None:
            keep_staged_for_async = True
    finally:
        if not keep_staged_for_async:
            cleanup_job_dir(job_dir, workspace)

    if args.json:
        _emit_json(result)
    elif args.no_wait:
        _emit_text(result["taskRef"])
    else:
        _emit_text(result["conclusion"])
    return 0


def _parse_review_files(raw_items: list[str], workspace: Path) -> list[str]:
    ws_root = workspace.expanduser().resolve()
    parsed: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        for part in str(item).split(","):
            clean = part.strip().replace("\\", "/")
            if not clean:
                continue
            p = Path(clean)
            if p.is_absolute() or ".." in p.parts:
                raise GwebError("invalid_review_file", f"Review file must be a safe relative path inside --repo: {clean}")
            target = ws_root / p
            if target.exists() and _has_symlink_hop(target, ws_root):
                raise GwebError("symlink_not_allowed", f"Review file contains symbolic link: {clean}")
            if not target.resolve(strict=False).is_relative_to(ws_root):
                raise GwebError("invalid_review_file", f"Review file escapes --repo: {clean}")
            norm = p.as_posix()
            if norm not in seen:
                seen.add(norm)
                parsed.append(norm)
    return parsed


def cmd_review(args: argparse.Namespace) -> int:
    if args.timeout < 1 or args.timeout > 3600:
        raise GwebError("invalid_timeout", "--timeout must be between 1 and 3600 seconds")

    workspace = Path(args.repo).expanduser().resolve()
    if not workspace.is_dir():
        raise GwebError("invalid_repo", f"Repository directory does not exist: {args.repo}")

    focus_files = _parse_review_files(list(args.files or []), workspace)
    user_prompt = load_prompt(args.prompt, args.prompt_file, allow_empty=True)

    sections = [
        "请执行只读对抗代码审查（严禁修改文件或调用编辑/验收工具）。",
        "输出格式硬性要求：\n"
        "- 首行必须输出 `FINAL VERDICT: GO` 或 `FINAL VERDICT: NO-GO`。\n"
        "- 请将全部 `BLOCKER` 与 `WARNING` 要点及精确的 `文件:行号` 放在回复最前面 400 字以内，避免摘要截断。",
    ]
    if focus_files:
        file_list = "\n".join(f"- {f}" for f in focus_files)
        sections.append(f"重点审查文件：\n{file_list}")
    if user_prompt:
        sections.append(f"补充审查要求：\n{user_prompt}")
    full_prompt = "\n\n".join(sections)

    project_id, _ = find_or_create_project(workspace)
    title = f"gweb review: {workspace.name}"
    if focus_files:
        title = f"gweb review: {', '.join(focus_files[:3])}"[:160]

    spec = build_consult_spec(
        title=title,
        prompt=full_prompt,
        timeout=args.timeout,
        card_id="gweb-review",
        scope="只读对抗代码审查，严禁修改任何工作区文件。",
    )
    result = _dispatch_wait_and_collect(
        project_id=project_id,
        spec=spec,
        timeout=args.timeout,
        no_wait=bool(args.no_wait),
        keep_open=bool(args.keep_open),
        attached_files=focus_files,
    )

    if args.json:
        _emit_json(result)
    elif args.no_wait:
        _emit_text(result["taskRef"])
    else:
        _emit_text(result["conclusion"])
    return 0


def _emit_json(payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n"
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(text.encode("utf-8"))
        buf.flush()
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


def _emit_text(text: str) -> None:
    out = text if text.endswith("\n") else (text + "\n")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(out.encode("utf-8"))
        buf.flush()
    else:
        sys.stdout.write(out)
        sys.stdout.flush()


def build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="gweb",
        description="Universal CLI for dispatching read-only consult/review tasks to geminiweb via Team Up.",
    )
    sub = root.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Check Team Up daemon, cli.geminiweb, and Remote MCP gateway health.")
    p_status.add_argument("--json", action="store_true", help="Output structured JSON.")
    p_status.add_argument(
        "--gateway-url",
        default=DEFAULT_GATEWAY_URL,
        help=f"Remote MCP gateway base URL (default: {DEFAULT_GATEWAY_URL}).",
    )

    p_ask = sub.add_parser("ask", help="Dispatch a read-only consult prompt to geminiweb and wait for conclusion.")
    p_ask.add_argument("prompt", nargs="?", default=None, help="Prompt text (optional if --prompt-file or stdin used).")
    p_ask.add_argument("--prompt-file", default=None, help="UTF-8 file containing the prompt.")
    p_ask.add_argument("--file", action="append", default=[], help="Attach UTF-8 file (repeatable, max 8, <=512 KiB each).")
    p_ask.add_argument("--repo", default=None, help="Target repository workspace (defaults to auto-managed gweb-inbox).")
    p_ask.add_argument("--title", default=None, help="Optional task title.")
    p_ask.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help=f"Wait timeout in seconds (default: {DEFAULT_TIMEOUT}).")
    p_ask.add_argument("--no-wait", action="store_true", help="Dispatch and return taskRef immediately without waiting.")
    p_ask.add_argument("--keep-open", action="store_true", help="Do not auto-accept the task after collecting conclusion.")
    p_ask.add_argument("--json", action="store_true", help="Output structured JSON.")

    p_review = sub.add_parser("review", help="Dispatch a read-only adversarial code review to geminiweb.")
    p_review.add_argument("--repo", required=True, help="Target repository path to review.")
    p_review.add_argument("--files", action="append", default=[], help="Comma-separated relative file paths to focus on.")
    p_review.add_argument("prompt", nargs="?", default=None, help="Optional extra review instructions.")
    p_review.add_argument("--prompt-file", default=None, help="Optional UTF-8 file with extra review instructions.")
    p_review.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help=f"Wait timeout in seconds (default: {DEFAULT_TIMEOUT}).")
    p_review.add_argument("--no-wait", action="store_true", help="Dispatch and return taskRef immediately without waiting.")
    p_review.add_argument("--keep-open", action="store_true", help="Do not auto-accept the task after collecting conclusion.")
    p_review.add_argument("--json", action="store_true", help="Output structured JSON.")

    return root


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    want_json = bool(getattr(args, "json", False))
    try:
        if args.command == "status":
            return cmd_status(args)
        if args.command == "ask":
            return cmd_ask(args)
        if args.command == "review":
            return cmd_review(args)
        raise GwebError("unknown_command", f"Unsupported command: {args.command}")
    except GwebError as exc:
        if want_json:
            _emit_json({"ok": False, "code": exc.code, "error": exc.message, **exc.details})
        else:
            sys.stderr.write(f"gweb error [{exc.code}]: {exc.message}\n")
            sys.stderr.flush()
        return exc.exit_code
    except KeyboardInterrupt:
        if want_json:
            _emit_json({"ok": False, "code": "interrupted", "error": "Interrupted by user"})
        else:
            sys.stderr.write("gweb error [interrupted]: Interrupted by user\n")
            sys.stderr.flush()
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
