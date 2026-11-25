"""Render the packaged board window for the accepted four- and six-branch ledgers."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

CAND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CAND / "src"))
sys.path.insert(0, str(CAND / "scripts"))

from trisession.adapters import build_registry  # noqa: E402
from trisession.core import Service  # noqa: E402
from trisession.snapshot import build_snapshot  # noqa: E402
from trisession.kimi_contract import to_kimi_2_2  # noqa: E402


def load_window():
    spec = importlib.util.spec_from_file_location("kimi_board", CAND / "window" / "kimi_board.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def find_edge() -> str:
    for candidate in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                      r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"):
        if Path(candidate).exists():
            return candidate
    raise SystemExit("Edge not found")


def render(window, snapshot: dict, profile: Path, width: int = 1280,
           scale: int = 1) -> tuple[str, Path]:
    state = window.WindowState("http://127.0.0.1:1", "", "", 8, contract="2.2")
    state.cache = to_kimi_2_2(snapshot)
    server = ThreadingHTTPServer(("127.0.0.1", 0), window.make_handler(state, False))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    shot = profile / f"shot-{width}-{scale}.png"
    try:
        proc = subprocess.run(
            [find_edge(), "--headless=new", "--disable-gpu", "--no-first-run",
             f"--user-data-dir={profile / ('profile-' + str(width) + '-' + str(scale))}",
             f"--window-size={width},900", f"--force-device-scale-factor={scale}",
             "--virtual-time-budget=3000", "--dump-dom", url],
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        subprocess.run(
            [find_edge(), "--headless=new", "--disable-gpu", "--no-first-run",
             f"--user-data-dir={profile / ('shot-' + str(width) + '-' + str(scale))}",
             f"--window-size={width},900", f"--force-device-scale-factor={scale}",
             f"--screenshot={shot}", "--virtual-time-budget=3000", url],
            capture_output=True, text=True, timeout=60)
        return proc.stdout, shot
    finally:
        server.shutdown()
        server.server_close()


def main() -> int:
    work = Path(sys.argv[1]).resolve()
    case = json.loads((work / "case.json").read_text(encoding="utf-8"))
    evidence = work / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    service = Service(work / "state", build_registry(work / "state", work / "config",
                                                     mode="synthetic"), source="synthetic")
    window = load_window()
    result = {"ok": False, "runId": os.environ.get("TRISESSION_RUN_ID", ""), "cases": [], "renders": {}}
    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp)
        for key, task_key in (("four", "task"), ("six", "taskSix")):
            snapshot = build_snapshot(service, case[task_key])
            (evidence / f"board-{key}-api.json").write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
            dom, shot = render(window, snapshot, profile)
            final_shot = evidence / f"window-{key}.png"
            shutil.copy2(shot, final_shot)
            (evidence / f"board-{key}-dom.html").write_text(dom, encoding="utf-8")
            cards = len(re.findall(r'class="[^"]*agent-card', dom))
            result["renders"][key] = {"cards": cards, "domBytes": len(dom),
                                      "screenshot": str(final_shot),
                                      "screenshotBytes": final_shot.stat().st_size}
            expected = 4 if key == "four" else 6
            result["cases"].append({"name": f"{key} window cards", "passed": cards == expected,
                                    "expected": expected, "actual": cards})
        # Narrow 420 CSS px at 200% scale: cards must still be present.
        snapshot = build_snapshot(service, case["taskSix"])
        narrow, narrow_shot = render(window, snapshot, profile, width=420, scale=2)
        final_narrow = evidence / "window-six-narrow-200.png"
        shutil.copy2(narrow_shot, final_narrow)
        narrow_cards = len(re.findall(r'class="[^"]*agent-card', narrow))
        result["renders"]["six-narrow-200"] = {"cards": narrow_cards,
                                               "screenshot": str(final_narrow),
                                               "screenshotBytes": final_narrow.stat().st_size,
                                               "domBytes": len(narrow)}
        result["cases"].append({"name": "six narrow 420px/200% cards",
                                "passed": narrow_cards == 6, "actual": narrow_cards})
        (evidence / "board-narrow-dom.html").write_text(narrow, encoding="utf-8")
    result["ok"] = all(c["passed"] for c in result["cases"])
    (evidence / "window-result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
