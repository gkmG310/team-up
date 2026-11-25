"""Build one portable Windows bundle from the tracked project and fixed design input."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = "docs/CANDIDATE.sha256"
METADATA = "CANDIDATE-METADATA.json"
BUNDLE = "BUNDLE-MANIFEST.json"
CLAIM_ZIP = "dist/trisession-claim-0.2.0.zip"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def json_bytes(data) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def zip_write(archive: ZipFile, files: dict[str, bytes]) -> None:
    for name, value in sorted(files.items()):
        archive.writestr(name, value)


def build(destination: Path, design_root: Path) -> None:
    names = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT,
    ).decode("utf-8").split("\0")
    excluded = {CANDIDATE, METADATA, BUNDLE, CLAIM_ZIP}
    payload = {name: (ROOT / name).read_bytes() for name in sorted(set(names) - excluded - {""})
               if not name.startswith(("dist/", "design/"))
               and "__pycache__" not in name.split("/")
               and not name.endswith((".pyc", ".pyo"))
               and (ROOT / name).is_file()}
    manifest = "".join(f"{digest(data)}  {name}\n" for name, data in payload.items()).encode("utf-8")
    candidate_sha = digest(manifest)
    metadata = json_bytes({"candidateSha256": candidate_sha, "fileCount": len(payload)})
    design = json.loads(payload["docs/KIMI-DESIGN-EVIDENCE.json"])
    if len(design["files"]) != 112:
        raise ValueError("fixed design manifest must contain 112 files")
    bundled_design = {}
    for item in design["files"]:
        rel = item["path"]
        path = (design_root / rel).resolve()
        if not path.is_relative_to(design_root):
            raise ValueError(f"design path escapes fixed input: {rel}")
        data = path.read_bytes()
        if digest(data) != item["sha256"].upper():
            raise ValueError(f"fixed design drift: {rel}")
        bundled_design[f"design/{design['design']}/{rel}"] = data
    inner = io.BytesIO()
    with ZipFile(inner, "w", compression=ZIP_DEFLATED) as archive:
        zip_write(archive, {**payload, METADATA: metadata})
    plugin = io.BytesIO()
    prefix = "mcp/kimiwork-plugin/"
    with ZipFile(plugin, "w", compression=ZIP_DEFLATED) as archive:
        zip_write(archive, {name.removeprefix(prefix): data for name, data in payload.items()
                            if name.startswith(prefix)})
    files = {**payload, **bundled_design, CANDIDATE: manifest, METADATA: metadata,
             CLAIM_ZIP: plugin.getvalue(),
             f"dist/trisession-windows-candidate-{candidate_sha[:8]}.zip": inner.getvalue()}
    files[BUNDLE] = json_bytes({name: digest(data) for name, data in sorted(files.items())})
    with ZipFile(destination, "x", compression=ZIP_DEFLATED) as archive:
        zip_write(archive, files)
    package_sha = digest(destination.read_bytes())
    sidecar = destination.with_suffix(".sha256.txt")
    with sidecar.open("x", encoding="ascii") as output:
        output.write(f"{package_sha}  {destination.name}\n")
        output.write(f"candidateManifestSha256={candidate_sha}\n")
    (ROOT / CANDIDATE).write_bytes(manifest)
    (ROOT / METADATA).write_bytes(metadata)
    print(json.dumps({"zip": str(destination), "zipSha256": package_sha,
                      "candidateSha256": candidate_sha, "candidateFiles": len(payload),
                      "bundleFiles": len(files), "designFiles": len(bundled_design)},
                     ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--design", type=Path, required=True)
    args = parser.parse_args()
    build(args.output.resolve(), args.design.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
