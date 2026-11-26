"""Entry point referenced by the generated Kimi Work pilot manifest."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from trisession.kimiwork_bridge import main

if __name__ == "__main__":
    raise SystemExit(main())
