#!/usr/bin/env python
"""受控运行器（R10 P1-2 发布门禁 + 第 5 项可搬移复验）。

必跑命令只能经受控运行器执行；运行器在启动命令前核验（失败即拒绝执行，退出码 3）：
  1. 自身脚本内容与 `docs/CONTROLLED-RUNNER.json` 的 runner 记录一致，且执行目录内
     `scripts/control_runner.py` 与当前运行器字节相同（候选绑定）；
  2. 当前解释器的 SHA-256 与完整版本串在 allowlist 中，且解释器是可执行映像（PE/ELF）；
  3. 执行前后候选清单 `docs/CANDIDATE.sha256` 与候选**实际字节**摘要均相同。

受控子进程环境只从公开 allowlist 重建（PATH/SystemRoot/TEMP/... + PYTHONPATH/
PYTHONIOENCODING/PYTHONUTF8/PYTHONWARNINGS），不继承真实投递/宿主授权等字段；
子进程输出以 UTF-8 显式解码并关闭管道；捕获文本出现 `Exception in thread` /
`UnicodeDecodeError` 等后台未处理异常时，命令按失败（退出码 125）进入测试结论。

每次执行产出证据片段 `<out>/<name>.json` 与日志 `<out>/<name>.log`，绑定：
完整 argv、执行目录、执行时候选清单 SHA、候选实际字节摘要、受控运行器身份、
解释器 SHA-256/版本、公开环境字段、退出码、超时、日志摘要。`--relative` 时
cwd/日志/env 路径按候选根记录为相对路径，证据可随交付目录搬移后复查。

用法（由 scripts/retest_evidence.py 调用）：
  python scripts/control_runner.py --name <必跑命令名> --out <证据目录>
  python scripts/control_runner.py --name <名> --out runs/x --root . --relative
  python scripts/control_runner.py --final-gate --out <证据目录> --evidence <evidence.json>
维护者有意更新运行器/解释器后，显式重建 allowlist 并随候选一并复核：
  python scripts/control_runner.py --write-allowlist
退出码：被执行命令的退出码；受控运行器拒绝执行 3；用法错误 2。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
RUNNER_REL = "scripts/control_runner.py"
ALLOWLIST_REL = "docs/CONTROLLED-RUNNER.json"
CANDIDATE_REL = "docs/CANDIDATE.sha256"
FINAL_GATE_NAME = "verify-release-final"
TIMEOUT_SECONDS = 900
EXECUTABLE_MAGIC = (b"MZ", b"\x7fELF")
# 受控子进程环境：只保留这些公开系统字段 + 下方显式注入的 Python 字段。
ENV_ALLOWLIST = (
    "PATH", "SystemRoot", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "USERPROFILE",
    "LOCALAPPDATA", "APPDATA", "PATHEXT", "COMSPEC", "HOMEDRIVE", "HOMEPATH",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
)
INJECTED_ENV = {
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUTF8": "1",
    # 降噪：测试进程不把句柄未收尾的 ResourceWarning 打进证据日志；
    # 后台未处理异常（Exception in thread / UnicodeDecodeError）仍由下方硬失败拒收。
    "PYTHONWARNINGS": "ignore::ResourceWarning",
}
RECORDED_ENV_KEYS = ("PYTHONPATH",) + tuple(INJECTED_ENV)
ENV_FORBIDDEN_PREFIX = "TRISESSION_"
BACKGROUND_FAILURE_MARKERS = ("Exception in thread", "UnicodeDecodeError")
LOG_ENCODING = "utf-8"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest().upper()


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def executable_image(path: Path) -> bool:
    try:
        head = path.read_bytes()[:4]
    except OSError:
        return False
    return any(head.startswith(magic) for magic in EXECUTABLE_MAGIC)


def text_of(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(LOG_ENCODING, errors="replace")
    return str(value)


def refuse(message: str) -> None:
    print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
    raise SystemExit(3)


def scripts_dir() -> Path:
    return IMPL / "scripts"


def import_gate():
    """导入同候选内 verify_release；运行器与门禁共用必跑清单与字节摘要算法。"""
    path = str(Path(__file__).resolve().parents[1] / "scripts")
    if path not in sys.path:
        sys.path.insert(0, path)
    import verify_release  # noqa: F401

    return verify_release


def required_commands() -> dict[str, list[str]]:
    return import_gate().REQUIRED_COMMANDS


def clean_env(root: Path, relative: bool) -> dict[str, str]:
    """只从公开 allowlist 重建子进程环境；不继承任何真实投递/宿主授权字段。"""
    env = {key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ}
    for key in list(env):
        if key.upper().startswith(ENV_FORBIDDEN_PREFIX):
            del env[key]
    env["PYTHONPATH"] = "src" if relative else str(root / "src")
    env.update(INJECTED_ENV)
    return env


def candidate_sha(root: Path) -> str:
    path = root / CANDIDATE_REL
    return sha_file(path) if path.is_file() else ""


def candidate_content_digest(root: Path) -> tuple[str, list[str]]:
    return import_gate().candidate_content_digest(root)


def verify_identity(root: Path) -> dict:
    """核验受控运行器与解释器身份；不通过则拒绝执行。"""
    allowlist_path = root / ALLOWLIST_REL
    try:
        allowlist = json.loads(allowlist_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        refuse(f"controlled runner allowlist unavailable: {exc}")
    runner_rel = RUNNER_REL
    runner_path = Path(__file__).resolve()
    runner_sha = sha_file(runner_path)
    recorded_runner = allowlist.get("runner") if isinstance(allowlist, dict) else None
    if not isinstance(recorded_runner, dict):
        refuse("controlled runner allowlist runner entry malformed")
    if str(recorded_runner.get("path") or "").replace("\\", "/").strip("/") != runner_rel:
        refuse("controlled runner path not allowlisted")
    if str(recorded_runner.get("sha256") or "").upper() != runner_sha:
        refuse("controlled runner sha not allowlisted; rerun --write-allowlist after review")
    candidate_runner = root / RUNNER_REL
    if not candidate_runner.is_file():
        refuse(f"controlled runner file missing in candidate: {RUNNER_REL}")
    if sha_file(candidate_runner) != runner_sha:
        refuse("controlled runner file differs from running runner")
    interpreter = Path(sys.executable).resolve()
    if not interpreter.is_file():
        refuse(f"interpreter missing: {interpreter}")
    interpreter_sha = sha_file(interpreter)
    entries = [item for item in (allowlist.get("interpreters") or []) if isinstance(item, dict)]
    entry = next((item for item in entries
                  if str(item.get("sha256") or "").upper() == interpreter_sha), None)
    if entry is None:
        refuse(f"interpreter sha not allowlisted: {interpreter_sha}")
    if str(entry.get("version") or "") != sys.version:
        refuse("interpreter version not allowlisted")
    if not executable_image(interpreter):
        refuse(f"interpreter is not an executable image: {interpreter}")
    return {"runner": runner_rel, "runnerSha256": runner_sha,
            "interpreter": str(interpreter), "interpreterSha256": interpreter_sha,
            "interpreterVersion": sys.version,
            "interpreterImplementation": platform.python_implementation()}


def background_failure(text: str) -> str:
    for marker in BACKGROUND_FAILURE_MARKERS:
        if marker in text:
            return marker
    return ""


def log_header(name: str, argv: list[str], cwd: str, candidate: str,
               identity: dict, env: dict[str, str], started: str,
               timeout_seconds: int, relative: bool) -> str:
    return ("# trisession-evidence\n"
            f"# command={name}\n"
            f"# argv={json.dumps(argv, ensure_ascii=False)}\n"
            f"# candidate={candidate}\n"
            f"# cwd={json.dumps(cwd, ensure_ascii=False)}\n"
            f"# runner={json.dumps(identity['runner'], ensure_ascii=False)}\n"
            f"# runnerSha256={identity['runnerSha256']}\n"
            f"# interpreter={json.dumps(identity['interpreter'], ensure_ascii=False)}\n"
            f"# interpreterSha256={identity['interpreterSha256']}\n"
            f"# interpreterVersion={json.dumps(identity['interpreterVersion'], ensure_ascii=False)}\n"
            f"# env={json.dumps(env, ensure_ascii=False, sort_keys=True)}\n"
            f"# envPolicy=allowlist\n"
            f"# encoding={LOG_ENCODING}\n"
            f"# timeoutSeconds={timeout_seconds}\n"
            f"# relativePaths={json.dumps(relative)}\n"
            f"# started={started}\n")


def relative_or_absolute(root: Path, path: Path, relative: bool) -> str:
    resolved = path.resolve()
    try:
        rel = resolved.relative_to(root.resolve())
    except ValueError:
        return str(resolved)
    return rel.as_posix() if relative else str(resolved)


def write_fragment(out_dir: Path, name: str, record: dict) -> None:
    (out_dir / f"{name}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def execute(name: str, argv: list[str], out_dir: Path, root: Path,
            relative: bool) -> int:
    """在受控条件下执行一条命令并落盘证据片段；返回命令退出码。"""
    identity = verify_identity(root)
    candidate_before = candidate_sha(root)
    content_before, content_problems = candidate_content_digest(root)
    if content_problems:
        refuse("candidate content not verified before execution: " + "; ".join(content_problems[:5]))
    env = clean_env(root, relative)
    env_record = {key: env[key] for key in RECORDED_ENV_KEYS if key in env}
    cwd = root.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = (out_dir / f"{name}.log").resolve()
    started = utc_now()
    start = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True,
                              encoding=LOG_ENCODING, errors="replace",
                              timeout=TIMEOUT_SECONDS)
        returncode, stdout, stderr = proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        returncode = 124
        stdout, stderr = text_of(exc.stdout), text_of(exc.stderr)
    except OSError as exc:
        returncode = 127
        stdout, stderr = "", f"failed to start command: {exc}"
    duration_ms = int((time.monotonic() - start) * 1000)
    finished = utc_now()
    failure = background_failure(stdout + "\n" + stderr)
    if failure and returncode == 0:
        returncode = 125
    cwd_record = "." if relative else str(cwd)
    log_record = relative_or_absolute(root, log_path, relative)
    content = (log_header(name, argv, cwd_record, candidate_before, identity, env_record,
                          started, TIMEOUT_SECONDS, relative)
               + stdout + ("\n[stderr]\n" + stderr if stderr else ""))
    encoded = content.encode(LOG_ENCODING)
    log_path.write_bytes(encoded)
    candidate_after = candidate_sha(root)
    content_after, content_after_problems = candidate_content_digest(root)
    record = {
        "name": name,
        "argv": argv,
        "cwd": cwd_record,
        "candidateManifest": CANDIDATE_REL,
        "candidateShaAtExecution": candidate_before,
        "candidateShaAfterExecution": candidate_after,
        "candidateContentSha256AtExecution": content_before,
        "candidateContentSha256AfterExecution": content_after or "",
        "runner": identity["runner"],
        "runnerSha256": identity["runnerSha256"],
        "interpreter": identity["interpreter"],
        "interpreterSha256": identity["interpreterSha256"],
        "interpreterVersion": identity["interpreterVersion"],
        "interpreterImplementation": identity["interpreterImplementation"],
        "env": env_record,
        "envPolicy": "allowlist",
        "encoding": LOG_ENCODING,
        "timeoutSeconds": TIMEOUT_SECONDS,
        "relativePaths": relative,
        "exit": returncode,
        "timedOut": timed_out,
        "startedAt": started,
        "finishedAt": finished,
        "durationMs": duration_ms,
        "log": log_record,
        "logSha256": sha_bytes(encoded),
        # 相对模式不记录可能含本机候选路径的 stdout 片段，保证证据整体可搬移。
        "stdoutTail": "" if relative else stdout[-1500:],
    }
    if failure:
        record["error"] = f"background failure in captured output: {failure}"
        record["backgroundFailure"] = failure
    if content_before != content_after or content_after_problems:
        record["error"] = record.get("error") or "candidate content changed during execution"
        write_fragment(out_dir, name, record)
        print(json.dumps({"ok": False, "error": record["error"], "name": name},
                         ensure_ascii=False))
        raise SystemExit(3)
    if candidate_before != candidate_after:
        record["error"] = record.get("error") or "candidate manifest changed during execution"
        write_fragment(out_dir, name, record)
        print(json.dumps({"ok": False, "error": record["error"], "name": name},
                         ensure_ascii=False))
        raise SystemExit(3)
    write_fragment(out_dir, name, record)
    return returncode


def write_allowlist(root: Path) -> int:
    runner_path = Path(__file__).resolve()
    interpreter = Path(sys.executable).resolve()
    data = {
        "version": 1,
        "createdAt": utc_now(),
        "runner": {"path": RUNNER_REL, "sha256": sha_file(runner_path)},
        "interpreters": [{
            "implementation": platform.python_implementation(),
            "sha256": sha_file(interpreter),
            "version": sys.version,
        }],
    }
    path = root / ALLOWLIST_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": True, "allowlist": str(path),
                      "runnerSha256": data["runner"]["sha256"],
                      "interpreterSha256": data["interpreters"][0]["sha256"]},
                     ensure_ascii=False))
    return 0


def build_out_dir(root: Path, out_value: str) -> Path:
    path = Path(out_value)
    return path.resolve() if path.is_absolute() else (root / path).resolve()


def main() -> int:
    parser = argparse.ArgumentParser(description="受控运行器（R10 P1-2 / 第 5 项）")
    parser.add_argument("--root", default=str(IMPL), help="候选根（默认运行器所在候选）")
    parser.add_argument("--name", default="", help="必跑命令名（见 verify_release.REQUIRED_COMMANDS）")
    parser.add_argument("--out", default="", help="证据片段输出目录（相对候选根或绝对）")
    parser.add_argument("--relative", action="store_true",
                        help="记录相对路径（cwd/日志/env PYTHONPATH 相对候选根）")
    parser.add_argument("--final-gate", action="store_true", help="以受控方式执行 --final 门禁自检")
    parser.add_argument("--evidence", default="", help="--final-gate 使用的 evidence.json")
    parser.add_argument("--require-design", action="store_true",
                        help="--final-gate 追加固定设计输入逐字节重验")
    parser.add_argument("--write-allowlist", action="store_true", help="重建 docs/CONTROLLED-RUNNER.json")
    args = parser.parse_args()
    root = Path(args.root).resolve()
    if args.write_allowlist:
        return write_allowlist(root)
    if not args.out:
        parser.error("--out is required")
    out_dir = build_out_dir(root, args.out)
    if args.final_gate:
        if not args.evidence:
            parser.error("--evidence is required with --final-gate")
        evidence = Path(args.evidence)
        evidence_value = evidence.as_posix() if not evidence.is_absolute() else str(evidence.resolve())
        argv = [str(Path(sys.executable).resolve()), "scripts/verify_release.py",
                "--final", "--root", "." if args.relative else str(root),
                "--evidence", evidence_value]
        if args.relative:
            argv.append("--portable")
        if args.require_design:
            argv.append("--require-design")
        return execute(FINAL_GATE_NAME, argv, out_dir, root, args.relative)
    if not args.name:
        parser.error("--name or --final-gate is required")
    commands = required_commands()
    if args.name not in commands:
        parser.error(f"unknown required command: {args.name}")
    argv = [str(Path(sys.executable).resolve())] + list(commands[args.name])
    return execute(args.name, argv, out_dir, root, args.relative)


if __name__ == "__main__":
    raise SystemExit(main())
