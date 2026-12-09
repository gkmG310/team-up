"""Deterministic, bounded repository map generator for zero-exploration worker starts."""
from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import stat

_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", ".next", ".nuxt", "coverage",
    ".teamup", ".teamup-pydeps",
})
_KEY_CONFIG_FILES = frozenset({
    "package.json", "tsconfig.json", "vite.config.ts", "vite.config.js", "vite.config.mjs",
    "pyproject.toml", "pytest.ini", "requirements.txt", "setup.cfg", "makefile",
    "cargo.toml", "go.mod",
})


def _is_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


def build_repo_map_summary(
    workspace: Path,
    write_paths: Sequence[str] = (),
    *,
    max_chars: int = 2400,
    max_files_scanned: int = 4000,
) -> str:
    """Build a deterministic, read-only directory & neighborhood file map (paths only, no untrusted contents)."""
    if not workspace or not workspace.is_dir():
        return ""
    top_counts: dict[str, int] = {}
    config_files: list[str] = []
    neighborhood: list[str] = []
    focus_prefixes = tuple(
        sorted({
            str(Path(p.replace("\\", "/")).parent).replace("\\", "/").strip("./")
            for p in write_paths if isinstance(p, str) and p.strip() and p.strip() != "*"
        })
    )
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(workspace, topdown=True, followlinks=False):
        cur = Path(dirpath)
        rel_dir = "" if cur == workspace else cur.relative_to(workspace).as_posix()
        pruned = []
        for d in sorted(dirnames):
            if d.casefold() in _SKIP_DIRS or d.startswith(".teamup"):
                continue
            if _is_reparse(cur / d):
                continue
            pruned.append(d)
        dirnames[:] = pruned
        top = rel_dir.split("/", 1)[0] if rel_dir else "."
        for fname in sorted(filenames):
            scanned += 1
            if scanned > max_files_scanned:
                break
            rel_file = f"{rel_dir}/{fname}" if rel_dir else fname
            top_counts[top] = top_counts.get(top, 0) + 1
            if fname.casefold() in _KEY_CONFIG_FILES and len(config_files) < 16:
                config_files.append(rel_file)
            if focus_prefixes and len(neighborhood) < 40:
                if any(
                    (not pref and "/" not in rel_file)
                    or (pref and (rel_dir == pref or rel_dir.startswith(pref + "/")))
                    for pref in focus_prefixes
                ):
                    neighborhood.append(rel_file)
        if scanned > max_files_scanned:
            break

    lines = ["[REPO_MAP]"]
    if top_counts:
        summary_dirs = ", ".join(f"{k}/({v})" if k != "." else f"./({v})" for k, v in sorted(top_counts.items())[:24])
        lines.append("dirs: " + summary_dirs)
    if config_files:
        lines.append("configs: " + ", ".join(config_files))
    if os.path.lexists(workspace / ".teamup-pydeps"):
        lines.append("pydeps: .teamup-pydeps (for local pytest use PYTHONPATH=.teamup-pydeps)")
    if neighborhood:
        lines.append("target_files: " + ", ".join(neighborhood))
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 3].rstrip() + "..."
    return text
