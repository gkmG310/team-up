#!/usr/bin/env python
"""从已验证候选根生成可搬移交付目录（R10 第 5 项）。

交付目录不是 ZIP（避免 Windows ZIP 自包含），布局：
  Verify-R10.ps1        唯一入口：只用交付内相对路径；自动解压/复用候选、布置外置清单与 ZIP、
                        在干净子进程环境依次跑预检、全部必跑命令、生成全新证据、终检。
  README.md / RESULTS-INDEX.md
  BUNDLE-MANIFEST.json  交付文件 SHA-256 清单（入口启动时先自检）
  assets/CANDIDATE.sha256、trisession-claim-0.2.0.zip、trisession-windows-candidate-<8>.zip
  design/<name>/        112 项固定设计输入（与 implementation/ 同级，供 root.parent/design 查找）
  legacy/               旧 12 条日志重锚定为相对路径 + ARCHIVE-MANIFEST.json

前置：--root 必须先过 `verify_release.py --preflight`（清单与实际字节、双 ZIP、FROZEN、
设计证据一致），设计输入与旧证据必须可逐字节复核；否则 fail-closed 拒绝构建。

用法：
  python scripts/build_delivery_bundle.py --root . --out ../r10-delivery-<sha8> \
      --design-source ../design/v2.2.0-k01-k08-r2-candidate \
      --legacy-source ../acceptance/r10-delivery-20261121-1900
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
CANDIDATE_REL = "docs/CANDIDATE.sha256"
DESIGN_EVIDENCE_REL = "docs/KIMI-DESIGN-EVIDENCE.json"
CLAIM_ZIP_REL = "dist/trisession-claim-0.2.0.zip"
WINDOWS_ZIP_GLOB = "trisession-windows-candidate-*.zip"
PLUGIN_ENTRIES = {"kimi.plugin.json", "README.md", "skills/using-trisession/SKILL.md"}
LEGACY_MANIFEST = "ARCHIVE-MANIFEST.json"
VERIFY_ENTRY = "Verify-R10.ps1"
FINAL_GATE_NAME = "verify-release-final"
USER_HOME_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s\"']+")


def scripts_dir() -> Path:
    return Path(__file__).resolve().parent


def import_verify_release():
    path = str(scripts_dir())
    if path not in sys.path:
        sys.path.insert(0, path)
    import verify_release

    return verify_release


def sha_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest().upper()


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def copy_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def verify_windows_zip(zip_path: Path, manifest: dict[str, str],
                       candidate_manifest_file: Path) -> tuple[list[str], dict]:
    problems: list[str] = []
    info: dict = {"path": zip_path.name, "sha256": sha_file(zip_path)}
    expected_manifest = sha_file(candidate_manifest_file)
    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = {item.filename for item in archive.infolist() if not item.is_dir()}
            metadata = json.loads(archive.read("CANDIDATE-METADATA.json").decode("utf-8"))
            if str(metadata.get("candidateSha256") or "").upper() != expected_manifest:
                problems.append("windows candidate metadata candidateSha256 mismatch")
            if int(metadata.get("fileCount") or -1) != len(manifest):
                problems.append("windows candidate metadata fileCount mismatch")
            if names != set(manifest) | {"CANDIDATE-METADATA.json"}:
                problems.append("windows candidate entry set mismatch")
            for name, expected in manifest.items():
                if name not in names:
                    problems.append(f"windows candidate missing entry: {name}")
                    continue
                if sha_bytes(archive.read(name)) != expected:
                    problems.append(f"windows candidate drift: {name}")
            info["entries"] = len(names)
    except (zipfile.BadZipFile, KeyError, ValueError) as exc:
        problems.append(f"windows candidate zip unreadable: {exc}")
    return problems, info


def verify_claim_zip(zip_path: Path, root: Path) -> tuple[list[str], dict]:
    problems: list[str] = []
    info: dict = {"path": zip_path.name, "sha256": sha_file(zip_path)}
    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = {item.filename for item in archive.infolist() if not item.is_dir()}
            if names != PLUGIN_ENTRIES:
                problems.append(f"plugin entries mismatch: {sorted(names)}")
            for item in archive.infolist():
                if item.is_dir():
                    continue
                source = root / "mcp" / "kimiwork-plugin" / item.filename
                if not source.is_file():
                    problems.append(f"plugin entry without source: {item.filename}")
                elif sha_bytes(archive.read(item)) != sha_file(source):
                    problems.append(f"plugin drift: {item.filename}")
            info["entries"] = len(names)
    except zipfile.BadZipFile as exc:
        problems.append(f"plugin zip unreadable: {exc}")
    return problems, info


def load_design_evidence(root: Path) -> tuple[dict, list[str]]:
    path = root / DESIGN_EVIDENCE_REL
    if not path.is_file():
        return {}, ["design evidence manifest missing"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}, ["design evidence manifest unreadable"]
    if not isinstance(data, dict):
        return {}, ["design evidence manifest malformed"]
    return data, []


def copy_design(design_source: Path, design_name: str, evidence: dict,
                out_dir: Path) -> tuple[list[str], int, str]:
    problems: list[str] = []
    files = evidence.get("files") or []
    if int(evidence.get("fixedFileCount") or -1) != 112 or len(files) != 112:
        problems.append("design evidence count must be 112 fixed files")
    copied = 0
    for item in files:
        if not isinstance(item, dict):
            problems.append("design evidence entry malformed")
            continue
        rel = str(item.get("path") or "")
        if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
            problems.append(f"design path not portable: {rel}")
            continue
        source = design_source / rel
        if not source.is_file():
            problems.append(f"design source missing: {rel}")
            continue
        actual = sha_file(source)
        if actual.lower() != str(item.get("sha256") or "").lower():
            problems.append(f"design source drift: {rel}")
            continue
        copy_file(source, out_dir / "design" / design_name / rel)
        copied += 1
    digest = sha_bytes(json.dumps(
        [{"path": item["path"], "sha256": str(item["sha256"]).upper()}
         for item in files if isinstance(item, dict)], ensure_ascii=False,
        sort_keys=True).encode("utf-8")) if not problems else ""
    return problems, copied, digest


def escaped(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)[1:-1]


def sanitize_text(text: str, replacements: list[tuple[str, str]]) -> str:
    ordered = sorted({(source, target) for source, target in replacements if source},
                     key=lambda pair: len(pair[0]), reverse=True)
    result = text
    for source, target in ordered:
        result = result.replace(source, target)
        slash = source.replace("\\", "/")
        if slash != source:
            result = result.replace(slash, target.replace("\\", "/"))
    result = USER_HOME_RE.sub("<home>", result)
    return result


def reanchor_legacy(source_dir: Path, out_dir: Path) -> tuple[list[str], dict]:
    """把旧 12 条日志的头部/正文作者绝对路径重锚定为可搬移相对路径。"""
    problems: list[str] = []
    evidence_path = source_dir / "evidence.json"
    if not evidence_path.is_file():
        return [f"legacy evidence missing: {evidence_path}"], {}
    try:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    except ValueError:
        return ["legacy evidence unreadable"], {}
    results = [item for item in (evidence.get("results") or []) if isinstance(item, dict)]
    verify_release = import_verify_release()
    expected_names = list(verify_release.REQUIRED_COMMANDS) + [FINAL_GATE_NAME]
    by_name = {str(item.get("name") or ""): item for item in results}
    logs_dir = out_dir / "legacy" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    entries: list[dict] = []
    for name in expected_names:
        item = by_name.get(name)
        if item is None:
            problems.append(f"legacy evidence missing command: {name}")
            continue
        log_value = str(item.get("log") or "")
        source_log = Path(log_value) if log_value else source_dir / f"{name}.log"
        if not source_log.is_file():
            problems.append(f"legacy log missing: {name}: {source_log}")
            continue
        original = source_log.read_text(encoding="utf-8", errors="replace")
        cwd = str(item.get("cwd") or "")
        interpreter = str(item.get("interpreter") or "")
        env = item.get("env") if isinstance(item.get("env"), dict) else {}
        pythonpath = str(env.get("PYTHONPATH") or "")
        log_dir = str(Path(log_value).parent) if log_value else ""
        replacements = [
            (log_dir, "logs"),
            (cwd, "."),
            (interpreter, "python"),
            (str(Path(interpreter).parent), "<python-home>") if interpreter else ("", ""),
            (pythonpath, "src"),
            (escaped(cwd), "."),
            (escaped(interpreter), "python"),
            (escaped(log_dir), "logs"),
            (escaped(pythonpath), "src"),
        ]
        sanitized = sanitize_text(original, [(a, b) for a, b in replacements if a and b])
        header_lines = [line for line in sanitized.splitlines() if line.startswith("# ")]
        if any(re.search(r"[A-Za-z]:[\\/]", line) for line in header_lines):
            problems.append(f"legacy log header still absolute: {name}")
        if "C:\\Users" in sanitized or "C:/Users" in sanitized:
            problems.append(f"legacy log still points at user path: {name}")
        target = logs_dir / f"{name}.log"
        target.write_text(sanitized, encoding="utf-8")
        argv = item.get("argv") if isinstance(item.get("argv"), list) else []
        entries.append({
            "name": name,
            "command": name,
            "path": f"logs/{name}.log",
            "sha256": sha_file(target),
            "bytes": target.stat().st_size,
            "exit": item.get("exit"),
            "candidateShaAtExecution": str(item.get("candidateShaAtExecution") or "").upper(),
            "cwd": ".",
            "argvPortable": ["python"] + [str(value) for value in argv[1:]],
            "sourceLogSha256": sha_bytes(original.encode("utf-8")),
        })
    if problems:
        return problems, {}
    archive = {
        "format": 1,
        "archivedAt": utc_now(),
        "source": "R10 delivery 2026-11-21（作者机器旧证据）",
        "note": "旧日志头部/正文的作者绝对路径已重锚定为相对路径；正文其余工具路径原样保留，"
                "原始字节摘要见 sourceLogSha256。",
        "reanchorRules": [
            "旧候选根绝对路径 -> .",
            "旧解释器绝对路径 -> python",
            "旧解释器安装目录 -> <python-home>",
            "旧 PYTHONPATH -> src",
            "旧用户目录 -> <home>",
        ],
        "candidateSha": str(evidence.get("candidateSha") or "").upper(),
        "windowsZipSha": str(evidence.get("windowsZipSha") or "").upper(),
        "batch": str(evidence.get("batch") or ""),
        "logs": entries,
    }
    manifest_path = out_dir / "legacy" / LEGACY_MANIFEST
    manifest_path.write_text(json.dumps(archive, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
    (out_dir / "legacy" / "README.md").write_text(
        "# 旧证据归档（重锚定）\n\n"
        "旧 12 条日志来自作者机器，头部与正文中的作者绝对路径已替换为可搬移标记"
        "（`.` / `python` / `<python-home>` / `src` / `<home>`），其余历史输出保持原样。\n"
        f"相对路径与逐文件 SHA-256 见 `{LEGACY_MANIFEST}`；"
        "用 `python scripts/verify_release.py --legacy ../legacy` 复查。\n",
        encoding="utf-8")
    return [], {"logs": len(entries), "manifestSha256": sha_file(manifest_path)}


def write_readme(out_dir: Path, candidate_sha: str, design_name: str,
                 windows_zip_name: str, has_legacy: bool) -> None:
    legacy_line = ("旧 12 条日志已重锚定为相对路径，见 `legacy/`。" if has_legacy
                   else "**本交付未附旧日志。**")
    (out_dir / "README.md").write_text(
        "# 三原会话协作试点 · R10 可搬移复验交付\n\n"
        "本目录是**完整可搬移交付**：不写入作者原工作路径即可复验发布。\n\n"
        "## 一键复验（Windows PowerShell）\n\n"
        "```powershell\n"
        "powershell -NoProfile -ExecutionPolicy Bypass -File .\\Verify-R10.ps1\n"
        "```\n\n"
        "入口只用交付内相对路径，自动：\n"
        "1. 校验 `BUNDLE-MANIFEST.json` 中全部交付文件 SHA-256；\n"
        "2. 若 `implementation/` 不存在则解压候选 ZIP，否则复用已解压目录；\n"
        "3. 布置 `docs/CANDIDATE.sha256`、`dist/` 两个 ZIP（候选 ZIP 不嵌套自身）；\n"
        "4. 在干净子进程环境（只保留 PATH/SystemRoot/TEMP/PYTHONPATH/PYTHONIOENCODING 等公开字段，"
        "不继承真实投递/宿主授权）依次执行：预检 → 旧日志相对复查 → 全部必跑命令并生成全新证据 → 终检；\n"
        "5. 任一步非零整体失败，结果写入 `implementation/runs/verify-r10-<时间戳>/result.json`。\n\n"
        "## 交付内容\n\n"
        f"- `assets/`：候选清单 `CANDIDATE.sha256`、claim ZIP、候选 ZIP `{windows_zip_name}`"
        "（候选 ZIP 只在 assets 中，入口解压/复用 `implementation/`，不嵌套自身）\n"
        f"- `design/{design_name}/`：112 项固定设计输入（入口与终检逐字节重验）\n"
        f"- `legacy/`：{legacy_line}\n"
        "- `BUNDLE-MANIFEST.json`：交付文件清单（入口启动自检）\n\n"
        f"候选清单 SHA-256：`{candidate_sha}`\n\n"
        "## 环境要求 / 边界\n\n"
        "- Windows + Python 3.12（解释器 SHA-256/版本须命中候选内 "
        "`docs/CONTROLLED-RUNNER.json`；换机器复验需复核 runner 后显式重建 allowlist）。\n"
        "- 真实 Kimi/DSH 认证、投递、取消、审批保持关闭且未在本交付中使用；"
        "本交付只验证合成自检与发布门禁。\n",
        encoding="utf-8")
    (out_dir / "RESULTS-INDEX.md").write_text(
        "# 结果索引（由 Verify-R10.ps1 生成后查看）\n\n"
        "| 项 | 位置 |\n| --- | --- |\n"
        "| 一键复验结果 | `implementation/runs/verify-r10-<stamp>/result.json` |\n"
        "| 新证据索引 | `implementation/runs/retest-<stamp>/evidence.json` |\n"
        "| 各必跑命令日志 | `implementation/runs/retest-<stamp>/<command>.log` |\n"
        "| 入口步骤日志 | `implementation/runs/verify-r10-<stamp>/<step>.log` |\n"
        "| 旧日志归档 | `legacy/ARCHIVE-MANIFEST.json` |\n\n"
        "独立复查（候选根为当前目录）：\n\n"
        "```bat\n"
        "cd implementation\n"
        "python scripts\\verify_release.py --preflight --require-design\n"
        "python scripts\\verify_release.py --legacy ..\\legacy\n"
        "python scripts\\verify_release.py --final --root . --portable --require-design "
        "--evidence runs\\retest-<stamp>\\evidence.json\n"
        "```\n",
        encoding="utf-8")


def bundle_manifest(out_dir: Path, candidate_sha: str, candidate_content_sha: str,
                    candidate_entries: int,
                    design_name: str, design_digest: str, design_files: int,
                    windows_info: dict, claim_info: dict, legacy_info: dict | None,
                    entry_sha: str) -> dict:
    files = []
    for path in sorted(out_dir.rglob("*")):
        if not path.is_file() or path.name == "BUNDLE-MANIFEST.json":
            continue
        files.append({"path": path.relative_to(out_dir).as_posix(),
                      "sha256": sha_file(path), "bytes": path.stat().st_size})
    return {
        "format": 1,
        "createdAt": utc_now(),
        "candidateSha": candidate_sha,
        "candidateContentSha256": candidate_content_sha,
        "candidateEntries": candidate_entries,
        "candidateManifest": "assets/CANDIDATE.sha256",
        "windowsZip": windows_info,
        "claimZip": claim_info,
        "design": {"name": design_name, "source": f"design/{design_name}",
                   "files": design_files, "contentSha256": design_digest},
        "legacy": legacy_info,
        "verifyEntry": {"path": VERIFY_ENTRY, "sha256": entry_sha},
        "files": files,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="生成 R10 可搬移复验交付目录")
    parser.add_argument("--root", default=str(DEFAULT_ROOT), help="已验证候选根")
    parser.add_argument("--out", required=True, help="交付目录（不能位于候选根内）")
    parser.add_argument("--candidate-zip", default="", help="候选 Windows ZIP（默认 dist 下最新）")
    parser.add_argument("--claim-zip", default="", help="claim 插件 ZIP（默认 dist/trisession-claim-0.2.0.zip）")
    parser.add_argument("--design-source", default="", help="设计输入根目录（默认 ../design/<name>）")
    parser.add_argument("--legacy-source", default="",
                        help="旧证据目录（含 12 条 <command>.log/evidence.json；默认必填）")
    parser.add_argument("--without-legacy", action="store_true", help="明确不附旧日志（不推荐）")
    parser.add_argument("--force", action="store_true", help="允许覆盖已存在的非空交付目录")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    verify_release = import_verify_release()
    root = Path(args.root).resolve()
    out_dir = Path(args.out).resolve()
    problems: list[str] = []

    if out_dir == root or root in out_dir.parents:
        print(json.dumps({"ok": False,
                          "problems": ["交付目录不能位于候选根内（避免候选自包含）"]},
                         ensure_ascii=False, indent=2))
        return 1
    if not root.is_dir():
        print(json.dumps({"ok": False, "problems": [f"候选根不存在: {root}"]},
                         ensure_ascii=False, indent=2))
        return 1
    artifact_problems, hashes = verify_release.check_artifacts(root, require_design=False)
    problems.extend(artifact_problems)
    manifest = verify_release.candidate_manifest(root)
    if not manifest:
        problems.append("CANDIDATE.sha256 缺失或格式错误")
    candidate_sha = sha_file(root / CANDIDATE_REL) if (root / CANDIDATE_REL).is_file() else ""
    candidate_content_sha, content_problems = verify_release.candidate_content_digest(root)
    problems.extend(content_problems)
    candidate_manifest_file = root / CANDIDATE_REL

    windows_candidates = sorted((root / "dist").glob(WINDOWS_ZIP_GLOB)) if (root / "dist").is_dir() else []
    windows_zip = Path(args.candidate_zip).resolve() if args.candidate_zip else (
        windows_candidates[-1] if windows_candidates else None)
    if windows_zip is None:
        problems.append("windows candidate zip missing")
        windows_info: dict = {}
    else:
        zip_problems, windows_info = verify_windows_zip(windows_zip, manifest, candidate_manifest_file)
        problems.extend(zip_problems)
        windows_info["name"] = windows_zip.name
    claim_zip = Path(args.claim_zip).resolve() if args.claim_zip else root / CLAIM_ZIP_REL
    claim_problems, claim_info = verify_claim_zip(claim_zip, root)
    problems.extend(claim_problems)
    claim_info["name"] = claim_zip.name if claim_zip.is_file() else "trisession-claim-0.2.0.zip"

    design_data, design_problems = load_design_evidence(root)
    problems.extend(design_problems)
    design_name = str(design_data.get("design") or "") if design_data else ""
    design_source = (Path(args.design_source).resolve() if args.design_source
                     else (root.parent / "design" / design_name))
    if not design_name or not design_source.is_dir():
        problems.append(f"design input source missing: {design_source}")
    if not args.without_legacy and not args.legacy_source:
        problems.append("--legacy-source 必填（旧 12 条日志必须随交付；确不附请显式 --without-legacy）")

    if problems:
        print(json.dumps({"ok": False, "root": str(root), "problems": problems},
                         ensure_ascii=False, indent=2))
        return 1

    entry_source = root / VERIFY_ENTRY
    if not entry_source.is_file():
        entry_source = DEFAULT_ROOT / VERIFY_ENTRY
    if not entry_source.is_file():
        print(json.dumps({"ok": False, "problems": [f"缺少入口: {VERIFY_ENTRY}"]},
                         ensure_ascii=False, indent=2))
        return 1
    if out_dir.exists():
        if any(out_dir.iterdir()) and not args.force:
            print(json.dumps({"ok": False,
                              "problems": [f"交付目录已存在且非空: {out_dir}（--force 覆盖）"]},
                             ensure_ascii=False, indent=2))
            return 1
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # implementation/ 不预置：候选内容只在 assets 的 Windows ZIP 里，入口按需解压
    # （避免交付目录内出现第二份候选副本，也保证候选 ZIP 不嵌套自身）。
    assets = out_dir / "assets"
    copy_file(candidate_manifest_file, assets / "CANDIDATE.sha256")
    copy_file(claim_zip, assets / claim_info["name"])
    copy_file(windows_zip, assets / windows_info["name"])
    windows_info["path"] = f"assets/{windows_info['name']}"
    claim_info["path"] = f"assets/{claim_info['name']}"
    design_problems, design_files, design_digest = copy_design(
        design_source, design_name, design_data, out_dir)
    problems.extend(design_problems)
    if problems:
        print(json.dumps({"ok": False, "problems": problems}, ensure_ascii=False, indent=2))
        return 1
    legacy_info: dict | None = None
    if not args.without_legacy:
        legacy_problems, legacy_info = reanchor_legacy(Path(args.legacy_source).resolve(), out_dir)
        problems.extend(legacy_problems)
        if problems:
            print(json.dumps({"ok": False, "problems": problems},
                             ensure_ascii=False, indent=2))
            return 1
    copy_file(entry_source, out_dir / VERIFY_ENTRY)
    entry_sha = sha_file(out_dir / VERIFY_ENTRY)
    write_readme(out_dir, candidate_sha, design_name, windows_info["name"],
                 legacy_info is not None)
    manifest_payload = bundle_manifest(
        out_dir, candidate_sha, candidate_content_sha, len(manifest), design_name,
        design_digest, design_files, windows_info, claim_info, legacy_info, entry_sha)
    (out_dir / "BUNDLE-MANIFEST.json").write_text(
        json.dumps(manifest_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": True, "out": str(out_dir),
                      "candidateSha": candidate_sha,
                      "candidateEntries": len(manifest),
                      "designFiles": design_files,
                      "legacyLogs": (legacy_info or {}).get("logs", 0),
                      "windowsZipSha": windows_info.get("sha256", ""),
                      "claimZipSha": claim_info.get("sha256", ""),
                      "bundleFiles": len(manifest_payload["files"])},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
