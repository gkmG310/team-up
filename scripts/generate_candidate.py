"""生成 docs/CANDIDATE.sha256（交付树哈希清单，排除运行产物/密钥/证据目录）。"""
from __future__ import annotations

import hashlib
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
EXCLUDE_PARTS = {"runs", "state", "dist", "acceptance", "__pycache__", "__pycache__"}
EXCLUDE_NAMES = {"board-token"}


def included(path: Path) -> bool:
    rel = path.relative_to(IMPL)
    if any(part in EXCLUDE_PARTS for part in rel.parts):
        return False
    if path.name in EXCLUDE_NAMES or path.name.endswith(".token"):
        return False
    if rel.parts[0] == "tests" and path.name.startswith("_"):
        return False
    if rel.parts[0] == "tests" and path.suffix in (".bin", ".log"):
        return False
    if rel.parts[0] == "fixtures":
        return False
    if rel.parts[0] == "docs" and path.name in ("CANDIDATE.sha256",
                                                "DSH-2.2-CONFIRMATION-RESPONSE.md",
                                                "ROUND3-REPAIR.md",
                                                "ROUND4-REPAIR.md",
                                                "ROUND5-REPAIR.md",
                                                "ROUND6-REPAIR.md",
                                                "ROUND7-REPAIR.md",
                                                "R8-CANDIDATE.md",
                                                "R8-SECOND-STAGE.md",
                                                "R8-ARTIFACTS.md",
                                                "R8-EVIDENCE-INDEX.md",
                                                "CODEX-R8-REQUEST.md",
                                                "R9-REPAIR.md",
                                                "R9-ACCEPTANCE.md",
                                                "R9-ARTIFACTS.md",
                                                "R9-EVIDENCE-INDEX.md",
                                                "CODEX-R9-PROMPT.md",
                                                "R9B-REPAIR.md",
                                                "R9B-ACCEPTANCE.md",
                                                "R9B-ARTIFACTS.md",
                                                "R9B-EVIDENCE-INDEX.md",
                                                "CODEX-R9B-PROMPT.md",
                "R10-REPAIR.md", "R10-EVIDENCE-INDEX.md",
                "R10-START-STOP.md", "CODEX-R10-PROMPT.md"):
        return False
    if rel.parts[0] in ("src", "scripts", "docs", "config", "mcp"):
        if "__pycache__" in rel.parts:
            return False
    return path.suffix in (".py", ".md", ".json", ".cmd", ".js", ".cjs", ".css", ".html",
                           ".ps1", ".txt", ".sha256", ".toml", ".yaml", ".yml") or path.name in (
        "LICENSE", "README.md", "THIRD-PARTY-NOTICES.md")


def main() -> int:
    files = []
    for path in IMPL.rglob("*"):
        if path.is_file() and included(path):
            files.append(path)
    # 只收录实际交付范围，避免把临时/缓存带入
    files = [p for p in files if not any(part in ("__pycache__", "node_modules")
                                         for part in p.relative_to(IMPL).parts)]
    lines = []
    for path in sorted(files, key=lambda p: p.relative_to(IMPL).as_posix()):
        digest = hashlib.sha256(path.read_bytes()).hexdigest().upper()
        lines.append(f"{digest}  {path.relative_to(IMPL).as_posix()}")
    out = IMPL / "docs" / "CANDIDATE.sha256"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {out} files={len(lines)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


