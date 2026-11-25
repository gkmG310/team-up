"""一键复跑必跑命令（R10 P1-2：经受控运行器；第 5 项：可搬移相对证据）。

用法：
  python scripts/retest_evidence.py
  python scripts/retest_evidence.py --root . --relative --require-design
输出：<root>/runs/retest-<时间戳>/evidence.json、各命令日志与证据片段。
每条必跑命令由 `scripts/control_runner.py` 执行并绑定受控运行器/解释器身份、
完整 argv、执行目录、执行时候选清单 SHA、候选实际字节摘要、退出码、超时与日志摘要；
最后同样经受控运行器执行 `verify_release.py --final` 自检。`--relative` 时
所有路径按候选根记录为相对路径，证据随交付目录搬移后仍可 `--root` 复查。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
FINAL_GATE_NAME = "verify-release-final"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def required_commands(root: Path) -> dict[str, list[str]]:
    scripts = str(root / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    from verify_release import REQUIRED_COMMANDS

    return REQUIRED_COMMANDS


def call_runner(runner: Path, args: list[str], cwd: Path,
                timeout: int = 1200) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(runner), *args], cwd=str(cwd),
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


def read_fragment(out_dir: Path, name: str) -> dict | None:
    path = out_dir / f"{name}.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def describe_failure(result: subprocess.CompletedProcess) -> str:
    return (result.stdout.strip() + "\n" + result.stderr.strip()).strip()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="一键复跑必跑命令并归档可信执行依据")
    parser.add_argument("--root", default=str(IMPL), help="候选根（默认脚本所在候选）")
    parser.add_argument("--out", default="", help="证据输出目录（相对候选根或绝对，默认 runs/retest-<stamp>）")
    parser.add_argument("--relative", action="store_true",
                        help="证据与日志使用相对路径（可随交付目录搬移后复查）")
    parser.add_argument("--require-design", action="store_true",
                        help="终检追加固定设计输入逐字节重验")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = Path(args.root).resolve()
    runner = root / "scripts" / "control_runner.py"
    if not runner.is_file():
        print(f"controlled runner missing: {runner}")
        return 1
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_name = args.out.strip() or f"runs/retest-{stamp}"
    out_dir = Path(out_name)
    out_dir = out_dir.resolve() if out_dir.is_absolute() else (root / out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_arg = str(out_dir) if Path(out_name).is_absolute() else Path(out_name).as_posix()
    root_arg = "." if args.relative else str(root)
    commands = required_commands(root)
    results: list[dict] = []
    for name in commands:
        call_args = ["--name", name, "--out", out_arg, "--root", root_arg]
        if args.relative:
            call_args.append("--relative")
        proc = call_runner(runner, call_args, root)
        item = read_fragment(out_dir, name)
        if item is None:
            print(f"controlled runner refused {name}: exit={proc.returncode} "
                  f"{describe_failure(proc)}")
            return 1
        results.append(item)
        print(f"{name}: exit={item['exit']} timedOut={item['timedOut']} log={item['log']}")
    candidate = root / "docs" / "CANDIDATE.sha256"
    frozen = root / "window" / "FROZEN.json"
    zip_path = root / "dist" / "trisession-claim-0.2.0.zip"
    windows_zips = sorted((root / "dist").glob("trisession-windows-candidate-*.zip"))
    windows_zip = windows_zips[-1] if windows_zips else None
    kimi_manifest = root / "window" / "vendor" / "delivery-manifest.json"

    def recorded(path: Path | None) -> str:
        if path is None:
            return ""
        if args.relative:
            try:
                return path.resolve().relative_to(root).as_posix()
            except ValueError:
                return str(path.resolve())
        return str(path)

    gates = {item["name"]: item for item in results if item["name"].startswith("verify-release")}
    identity = results[0] if results else {}
    evidence = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "batch": stamp,
        "portable": args.relative,
        "candidateManifest": recorded(candidate),
        "candidateSha": sha(candidate) if candidate.exists() else "",
        "candidateManifestSha256": sha(candidate) if candidate.exists() else "",
        "frozenRecord": recorded(frozen),
        "frozenSha": sha(frozen) if frozen.exists() else "",
        "frozenSha256": sha(frozen) if frozen.exists() else "",
        "zipSha": sha(zip_path) if zip_path.exists() else "",
        "windowsZipSha": sha(windows_zip) if windows_zip else "",
        "windowsZipPath": recorded(windows_zip),
        "kimiDeliveryManifestSha256": sha(kimi_manifest) if kimi_manifest.exists() else "",
        "pythonPath": "src" if args.relative else str(root / "src"),
        "candidateEntries": (sum(1 for line in candidate.read_text(encoding="utf-8").splitlines()
                                 if line.strip()) if candidate.exists() else 0),
        "runner": identity.get("runner", ""),
        "runnerSha256": identity.get("runnerSha256", ""),
        "interpreter": identity.get("interpreter", ""),
        "interpreterSha256": identity.get("interpreterSha256", ""),
        "interpreterVersion": identity.get("interpreterVersion", ""),
        "candidateShaAtExecution": identity.get("candidateShaAtExecution", ""),
        "candidateContentSha256AtExecution": identity.get("candidateContentSha256AtExecution", ""),
        "results": results,
        "gates": gates,
        "ok": all(item["exit"] == 0 and item["timedOut"] is False for item in results),
    }
    evidence_path = out_dir / "evidence.json"
    evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    gate_args = ["--final-gate", "--out", out_arg, "--root", root_arg,
                 "--evidence", recorded(evidence_path)]
    if args.relative:
        gate_args.append("--relative")
    if args.require_design:
        gate_args.append("--require-design")
    proc = call_runner(runner, gate_args, root)
    final = read_fragment(out_dir, FINAL_GATE_NAME)
    if final is None:
        print(f"controlled runner refused {FINAL_GATE_NAME}: exit={proc.returncode} "
              f"{describe_failure(proc)}")
        return 1
    evidence["gates"][FINAL_GATE_NAME] = final
    evidence["results"].append(final)
    evidence["ok"] = bool(evidence["ok"] and final["exit"] == 0 and final["timedOut"] is False)
    evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{FINAL_GATE_NAME}: exit={final['exit']} log={final['log']}")
    print(json.dumps({"ok": evidence["ok"],
                      "evidence": recorded(evidence_path),
                      "batch": stamp,
                      "commands": len(commands) + 1},
                     ensure_ascii=False))
    return 0 if evidence["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
