#!/usr/bin/env python
"""两阶段送审门禁（R10 P1-2 + 第 5 项空目录复验）。

- --preflight：制品完整性（候选清单/FROZEN/插件精确条目/无临时文件/设计输入）。
- --final --evidence <path>：预检 + 证据索引绑定（候选/FROZEN/ZIP/设计摘要与必跑命令）。
  R10 P1-2 起，每条必跑命令还必须绑定可信执行依据：受控运行器身份
  （`scripts/control_runner.py` 的 SHA-256，经 `docs/CONTROLLED-RUNNER.json` allowlist 核验）、
  真实解释器 SHA-256/版本、完整 argv、执行目录 cwd、执行时候选清单 SHA、退出码与日志摘要。
  R10 第 5 项起额外绑定：
    * 候选**实际字节**摘要（`candidateContentSha256AtExecution/AfterExecution`，按清单逐文件）；
    * 受控子进程环境只允许公开字段（不继承真实投递/宿主授权）；
    * 后台未处理异常（`Exception in thread` / `UnicodeDecodeError`）视为证据不健康，直接拒绝；
    * `--portable`：要求记录与日志头使用相对路径，证据可随交付目录搬移后按 --root 复查；
    * `--legacy <dir>`：旧证据日志按相对路径复查，拒绝日志头/正文中的作者绝对路径；
    * `--require-design`：必须随交付提供 `design/<name>` 并逐字节重验固定设计文件。

用法：
  python scripts/verify_release.py --preflight
  python scripts/verify_release.py --final --evidence runs/retest-xxx/evidence.json
  python scripts/verify_release.py --preflight --require-design
  python scripts/verify_release.py --legacy ../legacy
  python scripts/verify_release.py --final --root . --evidence runs/retest-xxx/evidence.json --portable
退出码 0 通过；1 失败并列出具体原因。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import zipfile
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ENTRIES = {"kimi.plugin.json", "README.md", "skills/using-trisession/SKILL.md"}
REQUIRED_COMMANDS = {
    "unittest": ["-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
    "scenarios": ["scripts/run_scenarios.py"],
    "window-check": ["-m", "trisession.cli", "--source", "synthetic", "window-check"],
    "window-demo-command": ["-m", "trisession.cli", "--source", "synthetic",
                            "window", "--demo", "--no-launch"],
    "window-smoke": ["scripts/window_smoke.py"],
    "verify-candidate": ["scripts/verify_candidate.py"],
    "verify-release-preflight": ["scripts/verify_release.py", "--preflight"],
    "mcp": ["-m", "unittest", "tests.test_mcp", "-v"],
    "round7": ["-m", "unittest", "tests.test_round7", "-v"],
    "round8": ["-m", "unittest", "tests.test_round8", "tests.test_round8_bridge",
               "tests.test_round8_contract", "-v"],
    "round9": ["-m", "unittest", "tests.test_round9_window", "tests.test_round9_binding",
               "tests.test_release_gate", "tests.test_round8_contract", "-v"],
}
WINDOWS_ZIP_GLOB = "trisession-windows-candidate-*.zip"
CLAIM_ZIP_REL = "dist/trisession-claim-0.2.0.zip"
RUNNER_REL = "scripts/control_runner.py"
RUNNER_ALLOWLIST_REL = "docs/CONTROLLED-RUNNER.json"
CANDIDATE_REL = "docs/CANDIDATE.sha256"
FROZEN_REL = "window/FROZEN.json"
DESIGN_EVIDENCE_REL = "docs/KIMI-DESIGN-EVIDENCE.json"
LEGACY_MANIFEST = "ARCHIVE-MANIFEST.json"
EXECUTABLE_MAGIC = (b"MZ", b"\x7fELF")
# 证据只允许记录这些公开环境字段；真实投递/宿主授权不得进入证据。
ENV_RECORDED_ALLOWED = ("PYTHONPATH", "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONWARNINGS")
ENV_FORBIDDEN_PREFIX = "TRISESSION_"
# 后台线程未处理异常：日志出现即视为证据不健康（硬失败）。
BACKGROUND_FAILURE_MARKERS = ("Exception in thread", "UnicodeDecodeError")
# 句柄泄漏告警：记录为 warning（不作为通过/失败依据，整合轮单独收尾）。
BACKGROUND_WARNING_MARKERS = ("ResourceWarning: unclosed file",)
ABS_PATH_RE = re.compile(r"[A-Za-z]:[\\/]")


def sha_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest().upper()


def sha(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def normalized(value: object) -> str:
    return os.path.normcase(os.path.normpath(str(value)))


def relative_slash(value: object) -> str:
    return str(value).replace("\\", "/").strip("/")


def is_relative_path(value: object) -> bool:
    """相对路径：无盘符、不以 / 或 \\ 开头。"""
    if not isinstance(value, str) or not value:
        return False
    if value.startswith(("/", "\\")):
        return False
    return not re.match(r"^[A-Za-z]:", value)


def resolve_recorded(root: Path, value: object) -> Path:
    path = Path(str(value))
    if path.is_absolute():
        return path.resolve()
    return (root / path).resolve()


def executable_image(path: Path) -> bool:
    """真实可执行映像（PE/ELF）而非文本、空文件或仅同名文件。"""
    try:
        head = path.read_bytes()[:4]
    except OSError:
        return False
    return any(head.startswith(magic) for magic in EXECUTABLE_MAGIC)


def decode_header(raw: object) -> object:
    if raw is None:
        return None
    try:
        return json.loads(str(raw))
    except ValueError:
        return raw


def parse_log_header(text: str) -> dict[str, str]:
    header: dict[str, str] = {}
    for line in text.splitlines():
        if not line.startswith("# "):
            break
        body = line[2:]
        if "=" in body:
            key, value = body.split("=", 1)
            header.setdefault(key.strip(), value.strip())
    return header


def load_runner_allowlist(root: Path) -> tuple[dict, list[str]]:
    path = root / RUNNER_ALLOWLIST_REL
    if not path.is_file():
        return {}, [f"controlled runner allowlist missing: {RUNNER_ALLOWLIST_REL}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, [f"controlled runner allowlist unreadable: {RUNNER_ALLOWLIST_REL}"]
    if not isinstance(data, dict):
        return {}, ["controlled runner allowlist malformed"]
    problems: list[str] = []
    runner = data.get("runner")
    if not isinstance(runner, dict) or not relative_slash(runner.get("path") or ""):
        problems.append("controlled runner allowlist runner malformed")
    if not isinstance(runner, dict) or len(str(runner.get("sha256") or "")) != 64:
        problems.append("controlled runner allowlist runner sha malformed")
    interpreters = data.get("interpreters")
    if not isinstance(interpreters, list) or not interpreters:
        problems.append("controlled runner allowlist interpreters malformed")
    return data, problems


def allowed_interpreters(allowlist: dict) -> dict[str, dict]:
    entries = allowlist.get("interpreters") if isinstance(allowlist, dict) else None
    if not isinstance(entries, list):
        return {}
    return {str(item.get("sha256") or "").upper(): item
            for item in entries if isinstance(item, dict)}


def candidate_manifest(root: Path) -> dict[str, str]:
    path = root / CANDIDATE_REL
    if not path.exists():
        return {}
    manifest: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2:
            return {}
        manifest[parts[1].strip()] = parts[0].strip()
    return manifest


def candidate_content_digest(root: Path) -> tuple[str, list[str]]:
    """候选实际字节摘要：按清单逐文件哈希后对规范化行序列取 SHA-256。

    绑定的是执行目录的**实际内容**而不只是清单文件；清单与实际字节不符即返回问题。
    """
    manifest = candidate_manifest(root)
    if not manifest:
        return "", ["candidate manifest missing or malformed"]
    problems: list[str] = []
    lines: list[str] = []
    for rel in sorted(manifest):
        path = root / rel
        if not path.is_file():
            problems.append(f"candidate content missing: {rel}")
            continue
        actual = sha(path)
        if actual != manifest[rel]:
            problems.append(f"candidate content drift: {rel}")
            continue
        lines.append(f"{rel}:{actual}")
    if problems:
        return "", problems
    return sha_bytes(("\n".join(lines) + "\n").encode("utf-8")), []


def check_design_evidence(root: Path, require_design: bool = False) -> tuple[list[str], int]:
    """固定设计输入逐字节重验；require_design 时缺失设计输入即失败。"""
    path = root / DESIGN_EVIDENCE_REL
    if not path.is_file():
        return ["design evidence manifest missing"], 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return ["design evidence manifest unreadable"], 0
    problems: list[str] = []
    files = data.get("files") or []
    if int(data.get("fixedFileCount") or -1) != 112 or len(files) != 112:
        problems.append("design evidence count must be 112 fixed files")
    excluded = data.get("excluded") or []
    if not any(isinstance(item, dict) and item.get("path") == "r2-evidence/independent-results.json"
               for item in excluded):
        problems.append("design evidence must declare volatile regression file exclusion")
    design_root = root / "design" / str(data.get("design") or "")
    if not design_root.is_dir():
        design_root = root.parent / "design" / str(data.get("design") or "")
    if not design_root.is_dir():
        if require_design:
            problems.append("design input root missing: design/<name> 必须随交付提供")
        return problems, 0
    verified = 0
    for item in files:
        if not isinstance(item, dict):
            problems.append("design evidence entry malformed")
            continue
        rel = str(item.get("path") or "")
        if not is_relative_path(rel):
            problems.append(f"design evidence path not relative: {rel}")
            continue
        target = design_root / rel
        if not target.is_file():
            problems.append(f"design file missing: {rel}")
        elif hashlib.sha256(target.read_bytes()).hexdigest().lower() != str(item.get("sha256") or "").lower():
            problems.append(f"design file drift: {rel}")
        else:
            verified += 1
    return problems, verified


def check_windows_zip(root: Path, manifest: dict[str, str]) -> tuple[list[str], str]:
    problems: list[str] = []
    candidates = sorted((root / "dist").glob(WINDOWS_ZIP_GLOB)) if (root / "dist").is_dir() else []
    if not candidates:
        return ["windows candidate zip missing"], ""
    zip_path = candidates[-1]
    digest = sha(zip_path)
    expected_manifest = sha(root / CANDIDATE_REL)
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
            for name, hash_value in manifest.items():
                if name not in names:
                    problems.append(f"windows candidate missing entry: {name}")
                    continue
                if hashlib.sha256(archive.read(name)).hexdigest().upper() != hash_value:
                    problems.append(f"windows candidate drift: {name}")
    except (zipfile.BadZipFile, KeyError, ValueError):
        return [f"windows candidate zip unreadable: {zip_path.name}"], digest
    return problems, digest


def check_artifacts(root: Path, require_design: bool = False) -> tuple[list[str], dict[str, object]]:
    problems: list[str] = []
    manifest = candidate_manifest(root)
    if not manifest:
        return ["CANDIDATE.sha256 缺失或格式错误"], {}
    for name, expected in manifest.items():
        path = root / name
        if not path.exists():
            problems.append(f"candidate missing: {name}")
        elif sha(path) != expected:
            problems.append(f"candidate drift: {name}")
    if "docs/SEND-STANDARD.md" not in manifest:
        problems.append("candidate missing send standard")
    for temp in root.glob("_r*.py"):
        problems.append(f"temporary patch file in candidate root: {temp.name}")

    frozen_path = root / FROZEN_REL
    if not frozen_path.exists():
        problems.append("FROZEN.json missing")
    else:
        try:
            frozen = json.loads(frozen_path.read_text(encoding="utf-8"))
        except ValueError:
            frozen = {}
        for name, expected in (frozen.get("files") or {}).items():
            path = root / "window" / "vendor" / name
            if not path.exists() or sha(path) != expected:
                problems.append(f"frozen drift: {name}")

    zip_path = root / CLAIM_ZIP_REL
    if not zip_path.exists():
        problems.append("plugin zip missing")
    else:
        try:
            with zipfile.ZipFile(zip_path) as archive:
                names = {item.filename for item in archive.infolist() if not item.is_dir()}
                if names != PLUGIN_ENTRIES:
                    problems.append(f"plugin entries mismatch: {sorted(names)}")
                for item in archive.infolist():
                    if item.is_dir():
                        continue
                    source = root / "mcp" / "kimiwork-plugin" / item.filename
                    if not source.exists():
                        problems.append(f"plugin entry without source: {item.filename}")
                    elif hashlib.sha256(archive.read(item)).hexdigest() != sha(source).lower():
                        problems.append(f"plugin drift: {item.filename}")
        except zipfile.BadZipFile:
            problems.append("plugin zip is corrupt")

    windows_problems, windows_sha = check_windows_zip(root, manifest)
    problems.extend(windows_problems)
    design_problems, design_verified = check_design_evidence(root, require_design)
    problems.extend(design_problems)
    hashes: dict[str, object] = {
        "candidateSha": sha(root / CANDIDATE_REL) if (root / CANDIDATE_REL).exists() else "",
        "frozenSha": sha(frozen_path) if frozen_path.exists() else "",
        "zipSha": sha(zip_path) if zip_path.exists() else "",
        "windowsZipSha": windows_sha,
        "candidateEntries": len(manifest),
        "designFilesVerified": design_verified,
    }
    if design_verified == 112 and not design_problems:
        hashes["designSha"] = sha(root / DESIGN_EVIDENCE_REL)
    return problems, hashes


def check_env_record(name: str, env_value: object, cwd_path: Path | None,
                     portable: bool) -> list[str]:
    problems: list[str] = []
    if not isinstance(env_value, dict):
        return [f"evidence missing env: {name}"]
    unknown = [key for key in env_value if key not in ENV_RECORDED_ALLOWED]
    if unknown:
        problems.append(f"evidence env has non-allowlisted fields: {name}: {sorted(unknown)}")
    for key, value in env_value.items():
        if not isinstance(value, str) or not value:
            problems.append(f"evidence env value malformed: {name}: {key}")
        elif str(key).upper().startswith(ENV_FORBIDDEN_PREFIX):
            problems.append(f"evidence env must not carry real delivery authorization: {name}: {key}")
    pythonpath = env_value.get("PYTHONPATH")
    if not isinstance(pythonpath, str) or not pythonpath:
        problems.append(f"evidence missing env PYTHONPATH: {name}")
    else:
        if portable and not is_relative_path(pythonpath):
            problems.append(f"evidence env PYTHONPATH must be relative: {name}")
        if cwd_path is not None:
            if is_relative_path(pythonpath):
                expected = (cwd_path / pythonpath).resolve()
            else:
                expected = Path(pythonpath).resolve()
            if normalized(expected) != normalized(cwd_path / "src"):
                problems.append(f"evidence env PYTHONPATH mismatch: {name}")
    encoding = env_value.get("PYTHONIOENCODING")
    if not isinstance(encoding, str) or encoding.lower().replace("-", "") != "utf8":
        problems.append(f"evidence env PYTHONIOENCODING must be utf-8: {name}")
    return problems


def check_controlled_command(name: str, item: dict, expected_tail: list[str],
                             evidence_candidate: str, allowlist: dict,
                             root: Path, portable: bool = False) -> tuple[list[str], list[str]]:
    """校验单条必跑命令的可信执行依据；返回 (问题列表, 告警列表)。"""
    problems: list[str] = []
    warnings: list[str] = []
    argv = item.get("argv")
    if not isinstance(argv, list) or not argv:
        return [f"evidence missing argv: {name}"], warnings
    executable = Path(str(argv[0]))
    actual_args = [str(value).replace("\\", "/") for value in argv[1:]]
    normalized_expected = [value.replace("\\", "/") for value in expected_tail]
    if actual_args != normalized_expected:
        problems.append(f"evidence argv mismatch: {name}: {argv}")
    if not executable.is_file():
        problems.append(f"evidence executable missing: {name}: {executable}")
    exit_value = item.get("exit")
    if exit_value != 0 or isinstance(exit_value, bool):
        problems.append(f"evidence command failed: {name}: exit={item.get('exit')}")
    if item.get("timedOut") is True or item.get("timed_out") is True:
        problems.append(f"evidence command timed out: {name}")
    elif item.get("timedOut") is not False:
        problems.append(f"evidence missing timedOut flag: {name}")
    timeout_value = item.get("timeoutSeconds")
    if not isinstance(timeout_value, int) or isinstance(timeout_value, bool) or timeout_value <= 0:
        problems.append(f"evidence missing timeoutSeconds: {name}")
    duration_value = item.get("durationMs")
    if not isinstance(duration_value, int) or isinstance(duration_value, bool) or duration_value < 0:
        problems.append(f"evidence missing durationMs: {name}")
    if not str(item.get("startedAt") or "") or not str(item.get("finishedAt") or ""):
        problems.append(f"evidence missing execution timestamps: {name}")

    runner_entry = allowlist.get("runner") if isinstance(allowlist.get("runner"), dict) else {}
    allowed_runner_rel = relative_slash(runner_entry.get("path") or "")
    allowed_runner_sha = str(runner_entry.get("sha256") or "").upper()
    allowed = allowed_interpreters(allowlist)

    # 解释器身份：路径字段须等于 argv[0]，记录 SHA-256 须等于实际字节且命中 allowlist。
    interpreter_value = item.get("interpreter")
    if not isinstance(interpreter_value, str) or not interpreter_value:
        problems.append(f"evidence missing interpreter: {name}")
        interpreter_value = ""
    elif normalized(interpreter_value) != normalized(str(executable)):
        problems.append(f"evidence interpreter mismatch: {name}: {interpreter_value}")
    recorded_interp_sha = str(item.get("interpreterSha256") or "").upper()
    if not recorded_interp_sha:
        problems.append(f"evidence missing interpreter sha: {name}")
    # 实际被执行程序（argv[0]）的内容身份必须命中 allowlist；interpreter 字段须与之一致。
    interpreter_path = executable
    if interpreter_path.is_file() and recorded_interp_sha:
        if sha(interpreter_path) != recorded_interp_sha:
            problems.append(f"evidence interpreter hash mismatch: {name}")
        elif recorded_interp_sha not in allowed:
            problems.append(f"evidence interpreter not allowlisted: {name}: {recorded_interp_sha}")
        else:
            recorded_version = str(item.get("interpreterVersion") or "")
            if not recorded_version:
                problems.append(f"evidence missing interpreter version: {name}")
            elif recorded_version != str(allowed[recorded_interp_sha].get("version") or ""):
                problems.append(f"evidence interpreter version mismatch: {name}")
        if not executable_image(interpreter_path):
            problems.append(f"evidence interpreter not executable: {name}: {interpreter_path}")

    # 执行目录与候选**实际字节**绑定；独立副本绝对路径可不同，内容 SHA-256 必须一致。
    execution_candidate = str(item.get("candidateShaAtExecution") or "").upper()
    if not execution_candidate:
        problems.append(f"evidence missing candidateShaAtExecution: {name}")
    elif evidence_candidate and execution_candidate != evidence_candidate:
        problems.append(f"evidence candidateShaAtExecution mismatch: {name}")
    after_candidate = str(item.get("candidateShaAfterExecution") or "").upper()
    if not after_candidate:
        problems.append(f"evidence missing candidateShaAfterExecution: {name}")
    elif after_candidate != execution_candidate:
        problems.append(f"evidence candidate changed during execution: {name}")
    content_recorded = str(item.get("candidateContentSha256AtExecution") or "").upper()
    content_after = str(item.get("candidateContentSha256AfterExecution") or "").upper()
    if not content_recorded:
        problems.append(f"evidence missing candidateContentSha256AtExecution: {name}")
    elif len(content_recorded) != 64:
        problems.append(f"evidence candidateContentSha256AtExecution malformed: {name}")
    if not content_after:
        problems.append(f"evidence missing candidateContentSha256AfterExecution: {name}")
    elif content_recorded and content_after != content_recorded:
        problems.append(f"evidence candidate content changed during execution: {name}")
    cwd_value = item.get("cwd")
    cwd_path: Path | None = None
    if not isinstance(cwd_value, str) or not cwd_value:
        problems.append(f"evidence missing cwd: {name}")
    elif portable and not is_relative_path(cwd_value):
        problems.append(f"evidence cwd must be relative: {name}: {cwd_value}")
    else:
        cwd_path = resolve_recorded(root, cwd_value)
        if not cwd_path.is_dir():
            problems.append(f"evidence cwd missing: {name}: {cwd_value}")
            cwd_path = None
        else:
            manifest = cwd_path / CANDIDATE_REL
            if not manifest.is_file():
                problems.append(f"evidence cwd candidate manifest missing: {name}")
            elif execution_candidate and sha(manifest) != execution_candidate:
                problems.append(f"evidence cwd candidate mismatch: {name}")
            elif execution_candidate:
                cwd_manifest = candidate_manifest(cwd_path)
                if not cwd_manifest:
                    problems.append(f"evidence cwd candidate manifest malformed: {name}")
                for rel, expected_hash in cwd_manifest.items():
                    target = cwd_path / rel
                    if not target.is_file() or sha(target) != expected_hash:
                        problems.append(f"evidence cwd candidate content drift: {name}: {rel}")
                actual_content, content_problems = candidate_content_digest(cwd_path)
                problems.extend(f"evidence cwd candidate content: {name}: {value}"
                                for value in content_problems)
                if content_recorded and actual_content and actual_content != content_recorded:
                    problems.append(f"evidence cwd candidate content digest mismatch: {name}")
                if content_after and actual_content and content_after != actual_content:
                    problems.append(f"evidence cwd candidate content changed during execution: {name}")

    # 受控运行器绑定：allowlist 记录 + 执行目录内的运行器文件实体。
    runner_value = item.get("runner")
    runner_rel = relative_slash(runner_value) if isinstance(runner_value, str) else ""
    if not runner_rel:
        problems.append(f"evidence missing runner: {name}")
    elif runner_rel != allowed_runner_rel:
        problems.append(f"evidence runner mismatch: {name}: {runner_value}")
    runner_sha = str(item.get("runnerSha256") or "").upper()
    if not runner_sha:
        problems.append(f"evidence missing runner sha: {name}")
    elif allowed_runner_sha and runner_sha != allowed_runner_sha:
        problems.append(f"evidence runner hash mismatch: {name}")
    if cwd_path is not None and runner_rel:
        runner_file = cwd_path / runner_rel
        if not runner_file.is_file():
            problems.append(f"evidence runner file missing: {name}")
        elif runner_sha and sha(runner_file) != runner_sha:
            problems.append(f"evidence runner file hash mismatch: {name}")

    # 执行环境：只允许公开字段；PYTHONPATH 绑定执行目录下 src。
    problems.extend(check_env_record(name, item.get("env"), cwd_path, portable))

    # 日志：摘要 + 头部逐项绑定，日志头篡改不能与证据字段分开使用。
    log_value = str(item.get("log") or "")
    if not log_value:
        problems.append(f"evidence missing log: {name}")
        return problems, warnings
    if portable and not is_relative_path(log_value):
        problems.append(f"evidence log must be relative: {name}: {log_value}")
    log_path = resolve_recorded(root, log_value)
    try:
        content = log_path.read_bytes()
    except OSError as exc:
        problems.append(f"evidence log unreadable: {name}: {log_value}: {exc}")
        return problems, warnings
    recorded_log_sha = str(item.get("logSha256") or "").upper()
    if not recorded_log_sha:
        problems.append(f"evidence missing log hash: {name}")
    elif sha_bytes(content) != recorded_log_sha:
        problems.append(f"evidence log content hash mismatch: {name}")
    text = content.decode("utf-8", errors="replace")
    header = parse_log_header(text)
    if header.get("command") != name:
        problems.append(f"evidence log command mismatch: {name}")
        return problems, warnings
    for marker in BACKGROUND_FAILURE_MARKERS:
        if marker in text:
            problems.append(f"evidence log has unhandled background failure: {name}: {marker}")
    for marker in BACKGROUND_WARNING_MARKERS:
        if marker in text:
            warnings.append(f"evidence log handle warning: {name}: {marker}")
    if str(header.get("candidate") or "").upper() != evidence_candidate:
        problems.append(f"evidence log candidate mismatch: {name}")
    header_argv = decode_header(header.get("argv"))
    if header_argv != argv:
        problems.append(f"evidence log argv mismatch: {name}")
    header_cwd = decode_header(header.get("cwd"))
    if not isinstance(header_cwd, str) or not header_cwd:
        problems.append(f"evidence log cwd missing: {name}")
    else:
        if portable and not is_relative_path(header_cwd):
            problems.append(f"evidence log cwd must be relative: {name}: {header_cwd}")
        if isinstance(cwd_value, str) and cwd_value:
            if normalized(resolve_recorded(root, header_cwd)) != normalized(resolve_recorded(root, cwd_value)):
                problems.append(f"evidence log cwd mismatch: {name}")
    header_pairs = (
        ("runner", runner_value, relative_slash),
        ("interpreter", interpreter_value, normalized),
    )
    for key, expected, normalizer in header_pairs:
        actual = decode_header(header.get(key))
        if not isinstance(actual, str) or not actual:
            problems.append(f"evidence log {key} missing: {name}")
        elif isinstance(expected, str) and expected:
            if not normalizer(actual) == normalizer(expected):
                problems.append(f"evidence log {key} mismatch: {name}")
    header_hashes = (("runnerSha256", runner_sha), ("interpreterSha256", recorded_interp_sha))
    for key, expected in header_hashes:
        actual = str(header.get(key) or "").upper()
        if not actual:
            problems.append(f"evidence log {key} missing: {name}")
        elif expected and actual != expected:
            problems.append(f"evidence log {key} mismatch: {name}")
    header_version = decode_header(header.get("interpreterVersion"))
    if not isinstance(header_version, str):
        problems.append(f"evidence log interpreterVersion missing: {name}")
    elif isinstance(item.get("interpreterVersion"), str) and header_version != item["interpreterVersion"]:
        problems.append(f"evidence log interpreterVersion mismatch: {name}")
    header_env = decode_header(header.get("env"))
    if not isinstance(header_env, dict):
        problems.append(f"evidence log env missing: {name}")
    elif isinstance(item.get("env"), dict) and header_env != item["env"]:
        problems.append(f"evidence log env mismatch: {name}")
    header_timeout = decode_header(header.get("timeoutSeconds"))
    if not isinstance(header_timeout, int) or isinstance(header_timeout, bool):
        problems.append(f"evidence log timeoutSeconds missing: {name}")
    return problems, warnings


def check_legacy(root: Path, legacy_value: str) -> tuple[list[str], dict[str, object]]:
    """旧证据日志按相对路径复查；拒绝作者绝对路径与摘要不符。"""
    problems: list[str] = []
    legacy_dir = resolve_recorded(root, legacy_value)
    manifest_path = legacy_dir / LEGACY_MANIFEST
    if not manifest_path.is_file():
        return [f"legacy archive manifest missing: {legacy_value}"], {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError:
        return [f"legacy archive manifest unreadable: {legacy_value}"], {}
    if not isinstance(data, dict):
        return [f"legacy archive manifest malformed: {legacy_value}"], {}
    logs = data.get("logs")
    if not isinstance(logs, list) or not logs:
        return [f"legacy archive has no logs: {legacy_value}"], {}
    names: set[str] = set()
    for entry in logs:
        if not isinstance(entry, dict):
            problems.append("legacy log entry malformed")
            continue
        name = str(entry.get("name") or "")
        rel = str(entry.get("path") or "")
        if not name or not rel:
            problems.append("legacy log entry missing name/path")
            continue
        if name in names:
            problems.append(f"legacy duplicate log: {name}")
        names.add(name)
        if not is_relative_path(rel) or ".." in Path(rel).parts:
            problems.append(f"legacy log path not portable: {name}: {rel}")
            continue
        log_path = legacy_dir / rel
        if not log_path.is_file():
            problems.append(f"legacy log missing: {name}: {rel}")
            continue
        content = log_path.read_bytes()
        recorded_sha = str(entry.get("sha256") or "").upper()
        if not recorded_sha:
            problems.append(f"legacy log missing sha256: {name}")
        elif sha_bytes(content) != recorded_sha:
            problems.append(f"legacy log content hash mismatch: {name}")
        text = content.decode("utf-8", errors="replace")
        header = parse_log_header(text)
        if header.get("command") != name:
            problems.append(f"legacy log command mismatch: {name}")
        if "C:\\Users" in text or "C:/Users" in text:
            problems.append(f"legacy log points at author user path: {name}")
        header_lines = [line for line in text.splitlines() if line.startswith("# ")]
        for line in header_lines:
            if ABS_PATH_RE.search(line):
                problems.append(f"legacy log header has absolute path: {name}")
                break
    summary = {"legacyDir": legacy_value, "logs": len(logs),
               "candidateSha": str(data.get("candidateSha") or "").upper()}
    return problems, summary


def check_evidence(root: Path, evidence_path: Path, hashes: dict[str, object] | None = None,
                   require_design: bool = False, portable: bool = False) -> tuple[list[str], dict]:
    problems: list[str] = []
    warnings: list[str] = []
    if hashes is None:
        artifact_problems, hashes = check_artifacts(root, require_design)
        problems.extend(artifact_problems)
    if not evidence_path.exists():
        return [f"evidence index missing: {evidence_path}"], {"warnings": warnings}
    try:
        evidence_text = evidence_path.read_text(encoding="utf-8")
        evidence = json.loads(evidence_text)
    except ValueError:
        return ["evidence index unreadable"], {"warnings": warnings}
    for key in ("candidateSha", "frozenSha", "zipSha", "windowsZipSha"):
        actual = hashes.get(key)
        recorded = evidence.get(key)
        if not recorded:
            problems.append(f"evidence missing {key}")
        elif str(recorded).upper() != str(actual).upper():
            problems.append(f"evidence {key} mismatch")
    evidence_candidate = str(evidence.get("candidateSha") or "").upper()
    if evidence.get("candidateEntries") and hashes.get("candidateEntries"):
        if int(evidence["candidateEntries"]) != int(hashes["candidateEntries"]):
            problems.append("evidence candidateEntries mismatch")
    if portable:
        for key in ("pythonPath", "candidateManifest", "frozenRecord", "windowsZipPath"):
            value = evidence.get(key)
            if value and not is_relative_path(value):
                problems.append(f"evidence {key} must be relative for portable delivery")
        root_text = str(root.resolve())
        escaped = json.dumps(root_text, ensure_ascii=False)[1:-1]
        if normalized(root_text) in normalized(evidence_text) or normalized(escaped) in normalized(evidence_text):
            problems.append("evidence contains absolute candidate root path")
    allowlist, allowlist_problems = load_runner_allowlist(root)
    problems.extend(allowlist_problems)
    results = [item for item in (evidence.get("results") or []) if isinstance(item, dict)]
    by_name: dict[str, dict] = {}
    for item in results:
        name = str(item.get("name") or "")
        if not name:
            problems.append("evidence result without name")
            continue
        if name in by_name:
            problems.append(f"evidence duplicate command: {name}")
        by_name[name] = item
    for name, expected_tail in REQUIRED_COMMANDS.items():
        item = by_name.get(name)
        if item is None:
            problems.append(f"evidence missing command: {name}")
            continue
        command_problems, command_warnings = check_controlled_command(
            name, item, expected_tail, evidence_candidate, allowlist, root, portable)
        problems.extend(command_problems)
        warnings.extend(command_warnings)
    if evidence.get("ok") is not True:
        problems.append("evidence ok is not true")
    return problems, {"warnings": warnings}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="两阶段送审门禁（R10 P1-2 / 第 5 项）")
    parser.add_argument("--root", default=str(DEFAULT_ROOT))
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--final", action="store_true")
    parser.add_argument("--evidence", default="")
    parser.add_argument("--require-design", action="store_true",
                        help="必须随交付提供设计输入并逐字节重验 112 项固定设计")
    parser.add_argument("--portable", action="store_true",
                        help="要求证据/日志头使用相对路径（交付目录搬移后可复查）")
    parser.add_argument("--legacy", default="",
                        help="旧证据归档目录（相对 --root 或绝对），按相对路径复查 12 条旧日志")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = Path(args.root).resolve()
    stage = "final" if args.final else "preflight"
    problems, hashes = check_artifacts(root, args.require_design)
    warnings: list[str] = []
    legacy_summary: dict[str, object] = {}
    if args.legacy:
        legacy_problems, legacy_summary = check_legacy(root, args.legacy)
        problems.extend(legacy_problems)
    if args.final:
        evidence = resolve_recorded(root, args.evidence) if args.evidence \
            else root / "runs" / "latest" / "evidence.json"
        extra, extra_info = check_evidence(root, evidence, hashes, args.require_design, args.portable)
        problems.extend(extra)
        warnings.extend(extra_info.get("warnings") or [])
    print(json.dumps({"ok": not problems, "stage": stage, "root": str(root),
                      "problems": problems, "warnings": warnings,
                      "legacy": legacy_summary, **hashes},
                     ensure_ascii=False, indent=2))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
