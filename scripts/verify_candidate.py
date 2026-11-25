"""校验 CANDIDATE.sha256 与 FROZEN.json 与当前树一致；供交付前/验收方复核。"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    problems: list[str] = []
    manifest = IMPL / "docs" / "CANDIDATE.sha256"
    if not manifest.is_file():
        problems.append("missing docs/CANDIDATE.sha256")
    else:
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            digest, rel = line.split("  ", 1)
            target = IMPL / rel
            if not target.is_file():
                problems.append(f"missing:{rel}")
            elif sha(target).upper() != digest.upper():
                problems.append(f"drift:{rel}")
    frozen = IMPL / "window" / "kimi_vendor" / "FROZEN.json"
    if not frozen.is_file():
        problems.append("missing window/FROZEN.json")
    else:
        record = json.loads(frozen.read_text(encoding="utf-8"))
        for name, digest in record.get("files", {}).items():
            target = IMPL / "window" / "kimi_vendor" / name
            if not target.is_file():
                problems.append(f"frozen-missing:{name}")
            elif sha(target).upper() != str(digest).upper():
                problems.append(f"frozen-drift:{name}")
    print(json.dumps({"ok": not problems, "problems": problems},
                     ensure_ascii=False, indent=2))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())

