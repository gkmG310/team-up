"""Run the shared DSH MCP client from its protected candidate directory."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")

from trisession.mcp_server import main

raise SystemExit(main())
