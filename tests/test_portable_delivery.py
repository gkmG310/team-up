"""R10 第 5 项：可搬移交付 + 空目录复验入口的真实端到端测试。

不依赖网络/真实宿主：用**合成候选夹具**（最小候选树，含伪造 12 条旧日志、112 项设计输入、
候选 ZIP、claim ZIP、FROZEN、设计证据）走真实链路——
  `scripts/build_delivery_bundle.py` 生成交付目录
  → 把作者原候选/设计路径移走
  → 把交付目录复制到另一条全新空路径
  → 用 Windows PowerShell 运行 `Verify-R10.ps1`
  → 断言预检、旧日志相对复查、12 条必跑命令、终检全部退出 0，且新证据全部相对路径可复查。

另含 fail-closed 反例：候选根漂移时构建拒绝；交付资产被篡改时入口整体失败。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
PY = Path(sys.executable).resolve()
SCRIPTS = IMPL / "scripts"
sys.path.insert(0, str(SCRIPTS))
import verify_release as vr  # noqa: E402
POWERSHELL = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / \
    "WindowsPowerShell" / "v1.0" / "powershell.exe"
DRIVE_PATH_RE = re.compile(r"[A-Za-z]:[\\/]")

STUB_TEST = "import unittest\n\n\nclass Smoke(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
ENV_TEST = """import os
import unittest


class CleanEnvironmentTest(unittest.TestCase):
    def test_no_real_delivery_authorization_inherited(self):
        self.assertNotIn("TRISESSION_ALLOW_REAL_DELIVERY", os.environ)
        self.assertNotIn("TRISESSION_HOST_AUTH", os.environ)
        self.assertNotIn("TRISESSION_REAL_TOKEN", os.environ)

    def test_utf8_controlled_environment(self):
        self.assertEqual(os.environ.get("PYTHONIOENCODING"), "utf-8")
        self.assertEqual(os.environ.get("PYTHONUTF8"), "1")
"""


def sha_bytes(content: bytes) -> str:
    import hashlib

    return hashlib.sha256(content).hexdigest().upper()


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def write_file(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def make_fixture(tmp: Path) -> dict:
    """构造一个可通过预检的合成候选根 + 设计输入 + 旧证据源。"""
    root = tmp / "fixture"
    for directory in ("docs", "dist", "scripts", "tests", "config", "window/vendor",
                      "window/kimi_vendor", "src/trisession", "mcp/kimiwork-plugin/skills/using-trisession"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    for name in ("control_runner.py", "verify_release.py", "retest_evidence.py",
                 "verify_candidate.py"):
        shutil.copyfile(SCRIPTS / name, root / "scripts" / name)
    write_file(root / "scripts" / "run_scenarios.py",
               'print("PASS synthetic-scenarios-stub 15/15")\n')
    write_file(root / "scripts" / "window_smoke.py", 'print(\'{"ok": true}\')\n')
    write_file(root / "src" / "trisession" / "__init__.py", "")
    write_file(root / "src" / "trisession" / "cli.py",
               "import json\nimport sys\n\nprint(json.dumps({'ok': True, 'command': sys.argv[1:]}))\n")
    for name in ("test_mcp.py", "test_round7.py", "test_round8.py", "test_round8_bridge.py",
                 "test_round8_contract.py", "test_round9_window.py", "test_round9_binding.py",
                 "test_release_gate.py"):
        write_file(root / "tests" / name, STUB_TEST)
    write_file(root / "tests" / "test_smoke.py", ENV_TEST)
    write_file(root / "docs" / "SEND-STANDARD.md", "# 发送标准（合成夹具）\n")
    write_file(root / "README.md", "# 合成候选夹具\n")
    write_file(root / "LICENSE", "MIT\n")
    write_file(root / "config" / "harnesses.json", json.dumps({"harnesses": []}))
    write_file(root / "window" / "vendor" / "app.js", "// vendor\n")
    write_file(root / "window" / "FROZEN.json",
               json.dumps({"files": {"app.js": sha_file(root / "window" / "vendor" / "app.js")}}))
    write_file(root / "window" / "kimi_vendor" / "app.js", "// kimi design\n")
    write_file(root / "window" / "kimi_vendor" / "FROZEN.json",
               json.dumps({"files": {"app.js": sha_file(root / "window" / "kimi_vendor" / "app.js")}}))
    plugin = root / "mcp" / "kimiwork-plugin"
    write_file(plugin / "kimi.plugin.json", json.dumps({"name": "trisession"}))
    write_file(plugin / "README.md", "# plugin（合成夹具）\n")
    write_file(plugin / "skills" / "using-trisession" / "SKILL.md", "# skill\n")

    design_source = tmp / "design" / "v-synthetic"
    design_files = []
    for index in range(112):
        content = f"design-input-{index:03d}\n".encode()
        write_file(design_source / f"file-{index:03d}.txt", content)
        design_files.append({"path": f"file-{index:03d}.txt", "sha256": sha_bytes(content)})
    write_file(root / "docs" / "KIMI-DESIGN-EVIDENCE.json", json.dumps({
        "design": "v-synthetic",
        "fixedFileCount": 112,
        "excluded": [{"path": "r2-evidence/independent-results.json",
                      "reason": "volatile fixture"}],
        "files": design_files,
    }))

    # claim ZIP：与 mcp 源文件逐字节一致
    with zipfile.ZipFile(root / "dist" / "trisession-claim-0.2.0.zip", "w") as archive:
        for name in ("kimi.plugin.json", "README.md", "skills/using-trisession/SKILL.md"):
            archive.write(plugin / name, name)

    # 受控运行器 allowlist（解释器 = 本测试机 Python）
    write = subprocess.run(
        [str(PY), str(root / "scripts" / "control_runner.py"), "--root", str(root),
         "--write-allowlist"], cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    if write.returncode != 0:
        raise AssertionError(f"fixture allowlist failed: {write.stdout}{write.stderr}")

    # 候选清单（collect all files except runner outputs / external inputs）
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == "docs/CANDIDATE.sha256" or rel.startswith("dist/") or "__pycache__" in rel:
            continue
        files.append((rel, sha_file(path)))
    manifest_text = "\n".join(f"{digest}  {rel}" for rel, digest in files) + "\n"
    write_file(root / "docs" / "CANDIDATE.sha256", manifest_text)
    manifest_sha = sha_file(root / "docs" / "CANDIDATE.sha256")

    # windows candidate ZIP：清单文件 + 元数据，位于 dist/（不被候选清单收录）
    zip_path = root / "dist" / f"trisession-windows-candidate-{manifest_sha[:8]}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for rel, _ in files:
            archive.write(root / rel, rel)
        archive.writestr("CANDIDATE-METADATA.json", json.dumps({
            "candidateSha256": manifest_sha, "fileCount": len(files),
            "generatedFrom": "docs/CANDIDATE.sha256"}, ensure_ascii=False))

    legacy_source = make_legacy_source(tmp, root, manifest_sha)
    return {"root": root, "design_source": design_source,
            "legacy_source": legacy_source,
            "windows_zip": zip_path, "candidate_sha": manifest_sha}


def make_legacy_source(tmp: Path, root: Path, candidate_sha: str) -> Path:
    """构造作者机器风格的 12 条旧日志（绝对路径），供构建器重锚定。"""
    legacy = tmp / "legacy-source"
    logs = legacy / "logs"
    logs.mkdir(parents=True)
    author_root = "C:\\Users\\Author\\impl"
    interpreter = "C:\\Users\\Author\\AppData\\Local\\Programs\\Python\\Python312\\python.exe"
    batch = "retest-20260101-000000"
    log_dir = f"{author_root}\\runs\\{batch}"
    pythonpath = author_root + "\\src"
    results = []
    names = list(vr.REQUIRED_COMMANDS) + ["verify-release-final"]
    for name in names:
        tail = vr.REQUIRED_COMMANDS.get(name, ["scripts/verify_release.py", "--final"])
        argv = [interpreter] + list(tail)
        log_path = logs / f"{name}.log"
        env_json = json.dumps({"PYTHONPATH": pythonpath, "PYTHONIOENCODING": "utf-8"},
                              ensure_ascii=False)
        header = (
            "# trisession-evidence\n"
            f"# command={name}\n"
            f"# argv={json.dumps(argv, ensure_ascii=False)}\n"
            f"# candidate={candidate_sha}\n"
            f"# cwd={json.dumps(author_root, ensure_ascii=False)}\n"
            "# runner=\"scripts/control_runner.py\"\n"
            "# runnerSha256=" + "A" * 64 + "\n"
            f"# interpreter={json.dumps(interpreter, ensure_ascii=False)}\n"
            "# interpreterSha256=" + "B" * 64 + "\n"
            "# interpreterVersion=\"3.12.10 (fixture)\"\n"
            f"# env={env_json}\n"
            "# started=2026-11-21T11:22:38+00:00\n")
        body = (f"日志：{log_dir}\\{name}.log\n"
                f"trace: {interpreter.replace('python.exe', 'Lib')}\\unittest\\case.py:589\n")
        log_path.write_text(header + "\n" + body, encoding="utf-8")
        results.append({
            "name": name,
            "argv": argv,
            "cwd": author_root,
            "log": str(log_path),
            "exit": 0,
            "timedOut": False,
            "interpreter": interpreter,
            "env": {"PYTHONPATH": author_root + "\\src", "PYTHONIOENCODING": "utf-8"},
            "candidateShaAtExecution": candidate_sha,
            "candidateContentSha256AtExecution": "C" * 64,
            "candidateContentSha256AfterExecution": "C" * 64,
            "startedAt": "2026-11-21T11:22:38+00:00",
            "finishedAt": "2026-11-21T11:25:00+00:00",
            "durationMs": 1000,
            "logSha256": sha_file(log_path),
        })
    (legacy / "evidence.json").write_text(json.dumps({
        "batch": batch, "candidateSha": candidate_sha, "windowsZipSha": "D" * 64,
        "ok": True, "results": results,
    }, ensure_ascii=False), encoding="utf-8")
    return legacy


def build_bundle(tmp: Path, fixture: dict) -> Path:
    out = tmp / "delivery"
    result = subprocess.run(
        [str(PY), str(SCRIPTS / "build_delivery_bundle.py"),
         "--root", str(fixture["root"]), "--out", str(out),
         "--design-source", str(fixture["design_source"]),
         "--candidate-zip", str(fixture["windows_zip"]),
         "--legacy-source", str(fixture["legacy_source"])],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise AssertionError(f"bundle build failed:\n{result.stdout}\n{result.stderr}")
    return out


def powershell_command(script: Path) -> list[str]:
    return [str(POWERSHELL), "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", str(script)]


def run_entry(script: Path, cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(powershell_command(script), cwd=str(cwd), env=env or os.environ.copy(),
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=900)


def failure_text(result: subprocess.CompletedProcess) -> str:
    return (result.stdout or "") + (result.stderr or "")


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def find_result(bundle: Path) -> tuple[Path, dict]:
    results = sorted(bundle.glob("verify-r10/*/result.json"))
    if not results:
        raise AssertionError("verify-r10 result.json missing")
    return results[-1], load_json(results[-1])


@unittest.skipUnless(POWERSHELL.is_file(), "Windows PowerShell 5.1 required")
class PortableDeliveryTest(unittest.TestCase):
    maxDiff = None

    def test_build_and_verify_from_empty_directory(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            fixture = make_fixture(tmp)
            bundle = build_bundle(tmp, fixture)

            # ---- 交付目录结构：不是嵌套 ZIP 自身 ----
            self.assertTrue((bundle / "Verify-R10.ps1").is_file())
            self.assertTrue((bundle / "BUNDLE-MANIFEST.json").is_file())
            manifest = load_json(bundle / "BUNDLE-MANIFEST.json")
            self.assertEqual(manifest["candidateSha"], fixture["candidate_sha"])
            self.assertEqual(len(manifest["files"]), len([p for p in bundle.rglob("*") if p.is_file()]) - 1)
            self.assertTrue((bundle / manifest["windowsZip"]["path"]).is_file())
            self.assertTrue((bundle / manifest["claimZip"]["path"]).is_file())
            self.assertEqual(manifest["design"]["files"], 112)
            self.assertEqual(len(list((bundle / "design" / "v-synthetic").rglob("*.txt"))), 112)
            self.assertEqual(manifest["legacy"]["logs"], 12)
            self.assertTrue((bundle / "legacy" / "ARCHIVE-MANIFEST.json").is_file())
            # 候选只在 assets 的 ZIP 中；外置清单/ZIP 由入口布置，避免 ZIP 自包含/双份候选
            self.assertFalse((bundle / "implementation").exists())
            # 交付内不得出现作者原路径
            bundle_text = (bundle / "Verify-R10.ps1").read_text(encoding="utf-8")
            self.assertNotIn("Users\\Administrator", bundle_text)
            for log in (bundle / "legacy" / "logs").glob("*.log"):
                text = log.read_text(encoding="utf-8")
                self.assertNotIn("C:\\Users", text, log.name)
                header = [line for line in text.splitlines() if line.startswith("# ")]
                self.assertFalse(any(DRIVE_PATH_RE.search(line) for line in header), log.name)

            # ---- 作者原路径不可用：移走候选根/设计源，并把交付复制到另一条全新路径 ----
            removed = tmp / "removed-author-paths"
            removed.mkdir()
            shutil.move(str(fixture["root"]), str(removed / "fixture"))
            shutil.move(str(fixture["design_source"]), str(removed / "design-source"))
            fresh_parent = tmp / "fresh-empty-directory"
            fresh_parent.mkdir()
            fresh = fresh_parent / "R10-DELIVERY"
            shutil.copytree(bundle, fresh)
            elsewhere = tmp / "unrelated-cwd"
            elsewhere.mkdir()

            env = os.environ.copy()
            env.update({"TRISESSION_ALLOW_REAL_DELIVERY": "1",
                        "TRISESSION_HOST_AUTH": "must-not-leak",
                        "TRISESSION_REAL_TOKEN": "must-not-leak"})

            # ---- 第一次：入口自动解压候选 ZIP 并组装预检布局 ----
            first = run_entry(fresh / "Verify-R10.ps1", elsewhere, env)
            self.assertEqual(first.returncode, 0, failure_text(first))
            self.assertIn("PASS R10 portable verification", first.stdout)
            result_path, result = find_result(fresh)
            self.assertTrue(result["ok"], result.get("error"))
            self.assertTrue(result["layout"]["extracted"])
            steps = {step["name"]: step for step in result["steps"]}
            for required in ("identity", "digest-before", "preflight", "legacy",
                             "retest", "final", "digest-after"):
                self.assertIn(required, steps)
                self.assertTrue(steps[required]["ok"], (required, steps[required]))
            self.assertGreaterEqual(result["environment"]["filteredCallerVariableCount"], 3)
            self.assertEqual(result["candidate"]["contentSha256Before"],
                             result["candidate"]["contentSha256After"])
            self.assertEqual(result["candidate"]["contentSha256Before"],
                             manifest["candidateContentSha256"])
            self.assertEqual(result["bundle"]["manifestSha256"],
                             sha_file(fresh / "BUNDLE-MANIFEST.json"))
            for step in result["steps"]:
                self.assertFalse(Path(step["log"]).is_absolute(), step)
                self.assertFalse(Path(step["cwd"]).is_absolute(), step)
                log_path = fresh / step["log"]
                self.assertTrue(log_path.is_file(), step["log"])
                self.assertEqual(sha_file(log_path), step["logSha256"], step["name"])

            # ---- 新证据：12 条全绑定、相对路径、可独立复查 ----
            evidence_rel = result["evidence"]["path"]
            self.assertFalse(Path(evidence_rel).is_absolute())
            evidence_path = fresh / evidence_rel
            self.assertTrue(evidence_path.is_file())
            self.assertEqual(sha_file(evidence_path), result["evidence"]["sha256"])
            evidence = load_json(evidence_path)
            self.assertTrue(evidence["ok"])
            self.assertEqual(len(evidence["results"]), 12)
            evidence_text = evidence_path.read_text(encoding="utf-8")
            self.assertNotIn(str(fresh).replace("/", "\\"), evidence_text)
            for item in evidence["results"]:
                self.assertEqual(item["exit"], 0, item["name"])
                self.assertFalse(item["timedOut"], item["name"])
                self.assertFalse(Path(item["cwd"]).is_absolute(), item["name"])
                self.assertFalse(Path(item["log"]).is_absolute(), item["name"])
                self.assertEqual(item["candidateContentSha256AtExecution"],
                                 item["candidateContentSha256AfterExecution"], item["name"])
                self.assertFalse(any(key.startswith("TRISESSION_")
                                     for key in item["env"]), item["name"])
                log_path = fresh / "implementation" / item["log"]
                self.assertTrue(log_path.is_file(), item["log"])
                self.assertEqual(sha_file(log_path), item["logSha256"], item["name"])
                header = [line for line in log_path.read_text(encoding="utf-8").splitlines()
                          if line.startswith("# ")]
                portable_header = [line for line in header
                                   if not line.startswith(("# argv=", "# interpreter="))]
                self.assertFalse(any(DRIVE_PATH_RE.search(line) for line in portable_header),
                                 item["name"])

            # 独立复查（从交付根、相对 --root 重跑终检与旧日志复查）
            rel_evidence = evidence_rel.split("implementation/", 1)[-1]
            independent = subprocess.run(
                [str(PY), "scripts/verify_release.py", "--root", ".", "--final",
                 "--evidence", rel_evidence, "--portable", "--require-design"],
                cwd=str(fresh / "implementation"), capture_output=True, text=True,
                encoding="utf-8", errors="replace")
            self.assertEqual(independent.returncode, 0, failure_text(independent))
            legacy = subprocess.run(
                [str(PY), "scripts/verify_release.py", "--root", ".", "--legacy", "../legacy"],
                cwd=str(fresh / "implementation"), capture_output=True, text=True,
                encoding="utf-8", errors="replace")
            self.assertEqual(legacy.returncode, 0, failure_text(legacy))
            self.assertIn('"logs": 12', legacy.stdout)

            # ---- 第二次：复用已解压目录，入口不重复解压 ----
            second = run_entry(fresh / "Verify-R10.ps1", elsewhere, env)
            self.assertEqual(second.returncode, 0, failure_text(second))
            _, second_result = find_result(fresh)
            self.assertFalse(second_result["layout"]["extracted"])
            self.assertTrue(second_result["ok"], second_result.get("error"))
            self.assertTrue((fresh / "implementation" / "docs" / "CANDIDATE.sha256").is_file())

    def test_build_refuses_drifted_candidate_root(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            fixture = make_fixture(tmp)
            with (fixture["root"] / "src" / "trisession" / "__init__.py").open(
                    "a", encoding="utf-8") as handle:
                handle.write("# drift after manifest\n")
            result = subprocess.run(
                [str(PY), str(SCRIPTS / "build_delivery_bundle.py"),
                 "--root", str(fixture["root"]), "--out", str(tmp / "out"),
                 "--design-source", str(fixture["design_source"]),
                 "--candidate-zip", str(fixture["windows_zip"]),
                 "--legacy-source", str(fixture["legacy_source"])],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("candidate drift", result.stdout)

    def test_entry_fails_closed_on_tampered_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            fixture = make_fixture(tmp)
            bundle = build_bundle(tmp, fixture)
            path = bundle / "assets" / "CANDIDATE.sha256"
            path.write_bytes(path.read_bytes() + b"\n# tampered\n")
            result = run_entry(bundle / "Verify-R10.ps1", tmp)
            self.assertNotEqual(result.returncode, 0, failure_text(result))
            self.assertIn("bundle integrity failed", failure_text(result))


if __name__ == "__main__":
    unittest.main(verbosity=2)
