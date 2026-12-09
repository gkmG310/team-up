"""Deterministic, bounded repository map generator for zero-exploration worker starts."""
from __future__ import annotations

from collections.abc import Sequence
import ast
import os
from pathlib import Path
import re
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
_SYMBOL_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js"})
_TS_SYMBOL_RE = re.compile(
    r"^export\s+(?:(?:declare|default|abstract)\s+)*"
    r"(?:(async)\s+)?(function|class|const|interface|type)\s*(\*)?\s+([A-Za-z_$][\w$]*)"
)
_TS_NON_CODE_RE = re.compile(
    r"/\*[\s\S]*?\*/|//[^\r\n]*"
    r"|/(?![*/])(?:\\.|\[(?:\\.|[^\]])\]|[^/\\\r\n])+/[a-z]*"
    r"|\"(?:\\[\s\S]|[^\"\\])*\"|'(?:\\[\s\S]|[^'\\])*'|`(?:\\[\s\S]|[^`\\])*`"
)
_MAX_SYMBOL_FILES = 24
_MAX_SYMBOLS_PER_FILE = 80
_MAX_SYMBOL_FILE_CHARS = 256_000


def _is_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


def _clean_exclusive_path(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    path = value.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if path == "*":
        return path
    path = path.removesuffix("/**").rstrip("/")
    parsed = Path(path)
    if not path or parsed.drive or parsed.root or parsed.is_absolute() or ".." in parsed.parts:
        return ""
    return parsed.as_posix()


def _matches_exclusive(rel_file: str, exclusive_paths: Sequence[str]) -> bool:
    low = rel_file.casefold()
    for raw in exclusive_paths:
        path = raw.casefold()
        if path == "*" or low == path or low.startswith(path.rstrip("/") + "/"):
            return True
    return False


def _safe_existing_file(workspace: Path, rel_file: str) -> Path | None:
    candidate = workspace
    try:
        for part in Path(rel_file).parts:
            candidate = candidate / part
            if _is_reparse(candidate):
                return None
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(workspace.resolve(strict=True))
        return candidate if candidate.is_file() else None
    except (OSError, ValueError):
        return None


def _mask_ts_non_code(text: str) -> str:
    return _TS_NON_CODE_RE.sub(
        lambda match: "".join(ch if ch in "\r\n" else " " for ch in match.group(0)), text,
    )


def _extract_symbols(path: Path) -> list[str]:
    try:
        if path.suffix.casefold() not in _SYMBOL_SUFFIXES or _is_reparse(path) or not path.is_file():
            return []
        with path.open("r", encoding="utf-8", errors="replace") as source:
            text = source.read(_MAX_SYMBOL_FILE_CHARS)
    except OSError:
        return []

    symbols: list[str] = []
    if path.suffix.casefold() == ".py":
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, MemoryError):
            return []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = "class" if isinstance(node, ast.ClassDef) else (
                    "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                )
                symbols.append(f"  L{node.lineno} {kind} {node.name}")
                if len(symbols) >= _MAX_SYMBOLS_PER_FILE:
                    break
        return symbols

    brace_depth = 0
    masked_lines = _mask_ts_non_code(text).splitlines()
    for line_no, line in enumerate(masked_lines, 1):
        if brace_depth == 0:
            match = _TS_SYMBOL_RE.match(line)
            if match:
                kind = ("async " if match.group(1) else "") + match.group(2) + (match.group(3) or "")
                symbols.append(f"  L{line_no} export {kind} {match.group(4)}")
                if len(symbols) >= _MAX_SYMBOLS_PER_FILE:
                    break
        brace_depth = max(0, brace_depth + line.count("{") - line.count("}"))
    return symbols


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."


def build_repo_map_summary(
    workspace: Path,
    write_paths: Sequence[str] = (),
    *,
    max_chars: int = 2400,
    max_files_scanned: int = 4000,
) -> str:
    """Build a bounded directory map plus top-level symbols for approved source files."""
    if not workspace or not workspace.is_dir():
        return ""
    char_limit = max(0, min(int(max_chars), 4000))
    if char_limit == 0:
        return ""

    exclusive_paths = [p for p in (_clean_exclusive_path(raw) for raw in write_paths) if p]
    top_counts: dict[str, int] = {}
    config_files: list[str] = []
    neighborhood: list[str] = []
    symbol_files: list[str] = []
    symbol_seen: set[str] = set()
    focus_prefixes = tuple(
        sorted({
            str(Path(p.replace("\\", "/")).parent).replace("\\", "/").strip("./")
            for p in write_paths if isinstance(p, str) and p.strip() and p.strip() != "*"
        })
    )

    def add_symbol_file(rel_file: str) -> None:
        low = rel_file.casefold()
        if (
            len(symbol_seen) < _MAX_SYMBOL_FILES
            and low not in symbol_seen
            and Path(rel_file).suffix.casefold() in _SYMBOL_SUFFIXES
        ):
            symbol_seen.add(low)
            symbol_files.append(rel_file)

    for raw in exclusive_paths:
        if raw == "*" or Path(raw).suffix.casefold() not in _SYMBOL_SUFFIXES:
            continue
        if _safe_existing_file(workspace, raw) is not None:
            add_symbol_file(raw)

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
            if _matches_exclusive(rel_file, exclusive_paths) and not _is_reparse(cur / fname):
                add_symbol_file(rel_file)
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

    symbol_lines: list[str] = []
    for rel_file in sorted(symbol_files, key=str.casefold):
        safe_file = _safe_existing_file(workspace, rel_file)
        symbols = _extract_symbols(safe_file) if safe_file is not None else []
        if symbols:
            if not symbol_lines:
                symbol_lines.append("[SYMBOLS]")
            symbol_lines.append(f"{rel_file}:")
            symbol_lines.extend(symbols)

    base_text = "\n".join(lines)
    symbol_text = "\n".join(symbol_lines)
    if not symbol_text:
        return _truncate(base_text, char_limit)

    # Reserve at least half the budget for the base map and use the rest for symbols.
    symbol_budget = min(len(symbol_text), char_limit // 2)
    base_budget = char_limit - symbol_budget - 1
    if base_budget <= 0:
        return _truncate(symbol_text, char_limit)
    base_text = _truncate(base_text, base_budget)
    remaining = max(0, char_limit - len(base_text) - 1)
    return base_text + "\n" + _truncate(symbol_text, remaining)
