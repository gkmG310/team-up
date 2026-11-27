"""Run the bridge from the ACL-protected pilot package."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from trisession.antigravity_bridge import main

raise SystemExit(main())
