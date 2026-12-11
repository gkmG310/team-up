"""Team Up v0.3.x — Lean local-first multi-agent orchestrator daemon."""
from __future__ import annotations

import os
from pathlib import Path

VERSION = "0.3.1"
DEPLOYMENT_ID = f"TEAMUP-V{VERSION.replace('.', '')}-LOCAL"
DEFAULT_PORT = 8766
DEFAULT_DATA_ROOT = Path(os.environ.get("TEAMUP_DATA_ROOT") or r"D:\Teamup\data")
SUPPORTED_ROLES = ("codex", "antigravity", "opencode", "kimicode", "zcode", "dsh")
ALL_ROLES = SUPPORTED_ROLES + ("kimiwork",)
