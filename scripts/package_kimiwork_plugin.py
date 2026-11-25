"""打包 Kimi Work 个人插件样例为 zip（供 Plugin Builder/个人插件市场导入）。"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
PLUGIN = IMPL / "mcp" / "kimiwork-plugin"


def main() -> int:
    manifest = json.loads((PLUGIN / "kimi.plugin.json").read_text(encoding="utf-8"))
    out_dir = IMPL / "dist"
    out_dir.mkdir(exist_ok=True)
    target = out_dir / f"{manifest['name']}-{manifest['version']}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(PLUGIN.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(PLUGIN).as_posix())
    print(json.dumps({"ok": True, "zip": str(target),
                      "files": [p.relative_to(PLUGIN).as_posix()
                                for p in sorted(PLUGIN.rglob("*")) if p.is_file()]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
