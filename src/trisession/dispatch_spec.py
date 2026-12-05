"""Canonical path and size rules shared by the workbench and protected task start."""

import re


MAX_DISPATCH_TEXT = 8000
MAX_EXCLUSIVE_PATH = 128
_SEGMENT = re.compile(r"[a-zA-Z0-9_.-]+")
_WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", re.I)


def normalize_exclusive_path(value: object) -> str:
    """Accept a file or directory prefix, including a single trailing / or /**."""
    if not isinstance(value, str):
        raise ValueError("invalid_exclusive_path")
    path = value.removesuffix("/**") if value.endswith("/**") else value.removesuffix("/")
    if len(path) > MAX_EXCLUSIVE_PATH:
        raise ValueError("exclusive_path_too_long_max_128")
    if any(not _SEGMENT.fullmatch(part) or part.endswith(".") or part.lower() == ".git"
           or _WINDOWS_DEVICE.fullmatch(part) for part in path.split("/")):
        raise ValueError("invalid_exclusive_path")
    return path
