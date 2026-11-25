"""Build a portable Windows candidate zip from the fixed candidate manifest."""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
MANIFEST = IMPL / "docs" / "CANDIDATE.sha256"


def main() -> int:
    entries = []
    for line in MANIFEST.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, name = line.split("  ", 1)
        entries.append((name.strip(), digest.strip()))
    candidate_sha = hashlib.sha256(MANIFEST.read_bytes()).hexdigest().upper()
    out = IMPL / "dist" / f"trisession-windows-candidate-{candidate_sha[:8]}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, _ in entries:
            path = IMPL / name
            if path.is_file():
                archive.write(path, name)
        manifest_copy = json.dumps({
            "candidateSha256": candidate_sha,
            "fileCount": len(entries),
            "generatedFrom": str(MANIFEST),
        }, ensure_ascii=False, indent=2)
        archive.writestr("CANDIDATE-METADATA.json", manifest_copy)
    print(json.dumps({"zip": str(out), "sha256": hashlib.sha256(out.read_bytes()).hexdigest().upper(),
                      "files": len(entries)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
