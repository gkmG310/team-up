"""跨平台 CLI 包装：python scripts/tri.py <命令>。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
