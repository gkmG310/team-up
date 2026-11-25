"""High IL window with an empty, local fixture. No approval pipe or ledger."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import time

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "src"))
from trisession.admin_auth import get_current_windows_token_identity
from trisession.windows_approval import protect_high_window

out = Path(sys.argv[1])
protect_high_window(root)
import tkinter

spec = importlib.util.spec_from_file_location("isolated_approval_window", root / "scripts/approval_window.py")
widget = importlib.util.module_from_spec(spec)
spec.loader.exec_module(widget)
tk = tkinter.Tk
deadline = time.monotonic() + 180

def fixture_tk():
    app = tk()
    app.after(int((deadline - time.monotonic()) * 1000), app.destroy)
    app.after(350, lambda: out.write_text(json.dumps({
        "pid":os.getpid(), "token":get_current_windows_token_identity().redacted(),
        "windowMapped":bool(app.winfo_ismapped()), "isolatedFixture":True, "approvals":0, "writes":0,
    }, indent=2), encoding="utf-8"))
    return app

tkinter.Tk = fixture_tk

def fixture_call(op, **_values):
    if op != "approval_pending":
        raise RuntimeError("fixture has no approval decision route")
    return {"ok":True,"requests":[]}

raise SystemExit(widget.run_window(fixture_call))
