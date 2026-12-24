"""PyInstaller sidecar entry point for the Team Up daemon."""
from __future__ import annotations

import multiprocessing
import os
from pathlib import Path
import sys


def _ensure_stdio_streams() -> None:
    """Guard against sys.stdin/stdout/stderr being None under Windows --noconsole."""
    if sys.stdin is None:
        sys.stdin = open(os.devnull, "r", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main() -> int:
    _ensure_stdio_streams()
    multiprocessing.freeze_support()
    if not getattr(sys, "frozen", False):
        src_dir = Path(__file__).resolve().parents[1] / "src"
        if src_dir.is_dir() and str(src_dir) not in sys.path:
            sys.path.insert(0, str(src_dir))
    from teamupd.daemon import main as daemon_main

    return daemon_main()


if __name__ == "__main__":
    raise SystemExit(main())
