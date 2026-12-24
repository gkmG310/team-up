"""PyInstaller sidecar entry point for the Team Up daemon."""
from __future__ import annotations

import multiprocessing
from pathlib import Path
import sys


def main() -> int:
    src_dir = Path(__file__).resolve().parents[1] / "src"
    if src_dir.is_dir() and str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    from teamupd.daemon import main as daemon_main

    multiprocessing.freeze_support()
    return daemon_main()


if __name__ == "__main__":
    raise SystemExit(main())
