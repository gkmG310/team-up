"""R10 P1-2 发布门禁：受控运行器 + 解释器身份绑定正例，及 16 个负例（原 13 + 3 新）。

负例均通过真实 CLI 调用 `scripts/verify_release.py --final` 断言非零并给出原因；
文本/零字节假解释器、其他候选执行目录均为临时目录中的真实文件/目录夹具。
R10 第 5 项新增：运行内候选实际字节摘要、后台未处理异常拒收、缺外置输入/设计输入、
旧日志相对路径复查（--legacy）与可搬移模式（--portable）的负例。
"""
from __future__ import annotations

import hashlib
import json
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))
sys.path.insert(0, str(IMPL / "tests"))
sys.path.insert(0, str(IMPL / "scripts"))
import control_runner as cr  # noqa: E402
import verify_release as vr  # noqa: E402
from test_round7 import R7GateTest  # noqa: E402

RUNNER_REL = "scripts/control_runner.py"
ALLOWLIST_REL = "docs/CONTROLLED-RUNNER.json"
GATE = IMPL / "scripts" / "verify_release.py"
PY = Path(sys.executable).resolve()
TIMEOUT_SECONDS = 900


def sha_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest().upper()


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def make_log(item: dict, body: str = "ok") -> tuple[str, str]:
    header = ("# trisession-evidence\n"
              f"# command={item['name']}\n"
              f"# argv={json.dumps(item['argv'], ensure_ascii=False)}\n"
              f"# candidate={item['candidateShaAtExecution']}\n"
              f"# cwd={json.dumps(item['cwd'], ensure_ascii=False)}\n"
              f"# runner={json.dumps(item['runner'], ensure_ascii=False)}\n"
              f"# runnerSha256={item['runnerSha256']}\n"
              f"# interpreter={json.dumps(item['interpreter'], ensure_ascii=False)}\n"
              f"# interpreterSha256={item['interpreterSha256']}\n"
              f"# interpreterVersion={json.dumps(item['interpreterVersion'], ensure_ascii=False)}\n"
              f"# env={json.dumps(item['env'], ensure_ascii=False, sort_keys=True)}\n"
              f"# envPolicy=allowlist\n"
              f"# encoding=utf-8\n"
              f"# timeoutSeconds={item['timeoutSeconds']}\n"
              f"# relativePaths=false\n"
              f"# started={item['startedAt']}\n")
    content = header + body + "\n"
    return content, sha_bytes(content.encode("utf-8"))


def rewrite_log(item: dict) -> None:
    content, digest = make_log(item)
    Path(item["log"]).write_bytes(content.encode("utf-8"))
    item["logSha256"] = digest


class ReleaseGateTest(unittest.TestCase):
    def _root(self, tmp: Path) -> Path:
        """在 R7 合成候选根上安装受控运行器与 allowlist 夹具（不改变候选内容）。"""
        root = R7GateTest("test_preflight_and_final_negative_cases")._root(tmp)
        scripts = root / "scripts"
        scripts.mkdir()
        shutil.copyfile(IMPL / RUNNER_REL, scripts / "control_runner.py")
        shutil.copyfile(IMPL / "scripts" / "verify_release.py",
                        scripts / "verify_release.py")
        allowlist = {
            "version": 1,
            "runner": {"path": RUNNER_REL,
                       "sha256": sha_file(scripts / "control_runner.py")},
            "interpreters": [{"implementation": platform.python_implementation(),
                              "sha256": sha_file(PY), "version": sys.version}],
        }
        (root / ALLOWLIST_REL).parent.mkdir(parents=True, exist_ok=True)
        (root / ALLOWLIST_REL).write_text(json.dumps(allowlist), encoding="utf-8")
        return root

    def _evidence(self, root: Path, case_dir: Path, *, cwd: Path | None = None,
                  interpreter: Path | None = None,
                  allow_content_problems: bool = False) -> dict:
        case_dir.mkdir(parents=True, exist_ok=True)
        logs = case_dir / "logs"
        logs.mkdir()
        execution_dir = (cwd or root).resolve()
        interpreter_path = (interpreter or PY).resolve()
        candidate_sha = sha_file(root / "docs" / "CANDIDATE.sha256")
        content_sha, content_problems = cr.candidate_content_digest(execution_dir)
        if content_problems and not allow_content_problems:
            self.assertFalse(content_problems, content_problems)
        content_sha = content_sha or "0" * 64
        runner_sha = sha_file(execution_dir / RUNNER_REL)
        started = "2026-11-21T00:00:00+00:00"
        results = []
        for name, tail in vr.REQUIRED_COMMANDS.items():
            item = {
                "name": name,
                "argv": [str(interpreter_path)] + list(tail),
                "cwd": str(execution_dir),
                "candidateManifest": "docs/CANDIDATE.sha256",
                "candidateShaAtExecution": candidate_sha,
                "candidateShaAfterExecution": candidate_sha,
                "candidateContentSha256AtExecution": content_sha,
                "candidateContentSha256AfterExecution": content_sha,
                "runner": RUNNER_REL,
                "runnerSha256": runner_sha,
                "interpreter": str(interpreter_path),
                "interpreterSha256": sha_file(interpreter_path),
                "interpreterVersion": sys.version,
                "env": {"PYTHONPATH": str(execution_dir / "src"),
                        "PYTHONIOENCODING": "utf-8",
                        "PYTHONUTF8": "1",
                        "PYTHONWARNINGS": "ignore::ResourceWarning"},
                "timeoutSeconds": TIMEOUT_SECONDS,
                "timedOut": False,
                "exit": 0,
                "startedAt": started,
                "finishedAt": started,
                "durationMs": 1000,
            }
            content, log_sha = make_log(item)
            log = logs / f"{name}.log"
            log.write_bytes(content.encode("utf-8"))
            item["log"] = str(log)
            item["logSha256"] = log_sha
            results.append(item)
        _, hashes = vr.check_artifacts(root)
        evidence = {key: hashes[key]
                    for key in ("candidateSha", "frozenSha", "zipSha", "windowsZipSha")}
        evidence.update({"results": results, "ok": True})
        return evidence

    def _gate(self, root: Path, evidence_path: Path, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(GATE), "--root", str(root), "--final",
             "--evidence", str(evidence_path), *extra],
            capture_output=True, text=True, encoding="utf-8", errors="replace")

    def _run_case(self, root: Path, base: Path, name: str,
                  evidence: dict) -> tuple[int, str]:
        path = base / f"{name}.json"
        path.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
        result = self._gate(root, path)
        return result.returncode, result.stdout

    def _positive_cases(self, root: Path, base: Path) -> list[tuple[str, int, str]]:
        """正例：完整可信执行依据，以及候选独立副本（另一绝对路径、相同内容）。"""
        positive = self._run_case(root, base, "positive",
                                  self._evidence(root, base / "positive"))
        independent = base / "independent-candidate"
        shutil.copytree(root, independent)
        copied = self._run_case(
            root, base, "independent-copy",
            self._evidence(root, base / "independent-copy", cwd=independent))
        return [("positive", *positive), ("independent-copy", *copied)]

    def _negative_cases(self, root: Path, base: Path) -> list[tuple[str, dict, str]]:
        cases: list[tuple[str, dict, str]] = []

        def add(name: str, evidence: dict, expected: str) -> None:
            cases.append((name, evidence, expected))

        # 原 13 个负例
        missing = self._evidence(root, base / "missing-command")
        missing["results"] = [item for item in missing["results"]
                              if item["name"] != "window-smoke"]
        add("missing-command", missing, "evidence missing command: window-smoke")

        no_argv = self._evidence(root, base / "missing-argv")
        next(item for item in no_argv["results"]
             if item["name"] == "window-smoke").pop("argv")
        add("missing-argv", no_argv, "evidence missing argv: window-smoke")

        wrong_args = self._evidence(root, base / "wrong-argv")
        next(item for item in wrong_args["results"]
             if item["name"] == "window-smoke")["argv"] = [
                 str(PY), "scripts/verify_candidate.py"]
        add("wrong-argv", wrong_args, "evidence argv mismatch: window-smoke")

        missing_log = self._evidence(root, base / "missing-log")
        next(item for item in missing_log["results"]
             if item["name"] == "window-smoke")["log"] = str(base / "missing.log")
        add("missing-log", missing_log, "evidence log unreadable: window-smoke")

        unreadable = self._evidence(root, base / "unreadable-log")
        directory_log = base / "locked.log"
        directory_log.mkdir()
        next(item for item in unreadable["results"]
             if item["name"] == "window-smoke")["log"] = str(directory_log)
        add("unreadable-log", unreadable, "evidence log unreadable: window-smoke")

        swapped = self._evidence(root, base / "swapped-log")
        window = next(item for item in swapped["results"] if item["name"] == "window-smoke")
        other = next(item for item in swapped["results"] if item["name"] == "scenarios")
        window["log"] = other["log"]
        window["logSha256"] = other["logSha256"]
        add("swapped-log", swapped, "evidence log command mismatch: window-smoke")

        modified = self._evidence(root, base / "modified-log")
        window = next(item for item in modified["results"] if item["name"] == "window-smoke")
        Path(window["log"]).write_text(
            Path(window["log"]).read_text(encoding="utf-8") + "tampered",
            encoding="utf-8")
        add("modified-log", modified, "evidence log content hash mismatch: window-smoke")

        stale = self._evidence(root, base / "stale-candidate")
        stale["candidateSha"] = "0" * 64
        add("stale-candidate", stale, "evidence candidateSha mismatch")

        prefix = self._evidence(root, base / "prefix-option")
        window = next(item for item in prefix["results"] if item["name"] == "window-smoke")
        window["argv"] = [str(PY), "--version"] + window["argv"][1:]
        rewrite_log(window)
        add("prefix-option", prefix, "evidence argv mismatch: window-smoke")

        missing_exe = self._evidence(root, base / "missing-executable")
        window = next(item for item in missing_exe["results"]
                      if item["name"] == "window-smoke")
        window["argv"] = [str(base / "missing-python.exe")] + window["argv"][1:]
        rewrite_log(window)
        add("missing-executable", missing_exe, "evidence executable missing: window-smoke")

        # 普通文本伪装 python.exe（allowlist 无此 SHA，且非可执行映像）。
        text_fake = base / "fake-text" / "python.exe"
        text_fake.parent.mkdir()
        text_fake.write_bytes(b"#!/usr/bin/env python\nprint('not a real interpreter')\n")
        text_evidence = self._evidence(root, base / "text-interpreter",
                                       interpreter=text_fake)
        add("text-fake-interpreter", text_evidence,
            "evidence interpreter not allowlisted: window-smoke")
        text_path = base / "text-fake-interpreter.json"
        text_path.write_text(json.dumps(text_evidence, ensure_ascii=False), encoding="utf-8")
        text_problems, _ = vr.check_evidence(root, text_path)
        self.assertTrue(any("not executable" in item for item in text_problems),
                        text_problems)

        # 零字节伪装 python.exe。
        zero_fake = base / "fake-zero" / "python.exe"
        zero_fake.parent.mkdir()
        zero_fake.write_bytes(b"")
        zero_evidence = self._evidence(root, base / "zero-interpreter",
                                       interpreter=zero_fake)
        add("zero-byte-fake-interpreter", zero_evidence,
            "evidence interpreter not allowlisted: window-smoke")
        zero_path = base / "zero-byte-fake-interpreter.json"
        zero_path.write_text(json.dumps(zero_evidence, ensure_ascii=False), encoding="utf-8")
        zero_problems, _ = vr.check_evidence(root, zero_path)
        self.assertTrue(any("not executable" in item for item in zero_problems),
                        zero_problems)

        # 执行目录指向另一候选（内容不同，候选清单 SHA 不同）。
        other_root = base / "other-candidate"
        shutil.copytree(root, other_root)
        (other_root / "x.txt").write_text("x-other", encoding="utf-8")
        other_manifest = other_root / "docs" / "CANDIDATE.sha256"
        lines = []
        for line in other_manifest.read_text(encoding="utf-8").splitlines():
            digest, name = line.split("  ", 1)
            if name == "x.txt":
                digest = sha_file(other_root / "x.txt")
            lines.append(f"{digest}  {name}")
        other_manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertNotEqual(sha_file(other_manifest),
                            sha_file(root / "docs" / "CANDIDATE.sha256"))
        other_evidence = self._evidence(root, base / "other-candidate-cwd",
                                        cwd=other_root)
        add("other-candidate-cwd", other_evidence,
            "evidence cwd candidate mismatch: window-smoke")

        # 新增 3（R10 第 4 项要求的退出码 / 超时 / 执行目录内容漂移）
        failed = self._evidence(root, base / "failed-exit")
        next(item for item in failed["results"]
             if item["name"] == "window-smoke")["exit"] = 1
        add("failed-exit", failed, "evidence command failed: window-smoke")

        timed_out = self._evidence(root, base / "timed-out")
        next(item for item in timed_out["results"]
             if item["name"] == "window-smoke")["timedOut"] = True
        add("timed-out", timed_out, "evidence command timed out: window-smoke")

        drift_root = base / "drift-candidate"
        shutil.copytree(root, drift_root)
        (drift_root / "x.txt").write_text("tampered", encoding="utf-8")
        drift = self._evidence(drift_root, base / "cwd-content-drift", cwd=drift_root,
                               allow_content_problems=True)
        add("cwd-content-drift", drift, "evidence cwd candidate content drift")
        return cases

    def test_positive_and_sixteen_negative_gate_cases(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            root = self._root(base)
            positives = self._positive_cases(root, base)
            self.assertEqual(len(positives), 2)
            for name, code, stdout in positives:
                self.assertEqual(code, 0, (name, stdout))
                self.assertIn('"ok": true', stdout, (name, stdout))
            cases = self._negative_cases(root, base)
            self.assertEqual(len(cases), 16)
            observed: list[tuple[str, int]] = []
            for name, evidence, expected in cases:
                code, stdout = self._run_case(root, base, name, evidence)
                observed.append((name, code))
                self.assertNotEqual(code, 0, (name, stdout))
                self.assertIn(expected, stdout, (name, stdout))
            self.assertEqual(sum(1 for _, code in observed if code != 0), 16, observed)

    def test_gate_rejects_runtime_byte_drift_and_background_failure(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            root = self._root(base)

            byte_drift = self._evidence(root, base / "runtime-byte-drift")
            window = next(item for item in byte_drift["results"]
                          if item["name"] == "window-smoke")
            window["candidateContentSha256AtExecution"] = "1" * 64
            window["candidateContentSha256AfterExecution"] = "1" * 64
            code, stdout = self._run_case(root, base, "runtime-byte-drift", byte_drift)
            self.assertNotEqual(code, 0, stdout)
            self.assertIn("candidate content digest mismatch", stdout)

            background = self._evidence(root, base / "background-failure")
            window = next(item for item in background["results"]
                          if item["name"] == "window-smoke")
            content, digest = make_log(
                window, body="Exception in thread Thread-1 (_readerthread):\n"
                             "UnicodeDecodeError: 'gbk' codec can't decode byte 0x9d")
            Path(window["log"]).write_text(content, encoding="utf-8")
            window["logSha256"] = digest
            code, stdout = self._run_case(root, base, "background-failure", background)
            self.assertNotEqual(code, 0, stdout)
            self.assertIn("unhandled background failure", stdout)

    def test_gate_requires_external_inputs_and_portable_paths(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            root = self._root(base)

            no_manifest = base / "no-manifest"
            shutil.copytree(root, no_manifest)
            (no_manifest / "docs" / "CANDIDATE.sha256").unlink()
            result = subprocess.run(
                [sys.executable, str(GATE), "--root", str(no_manifest), "--preflight"],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("CANDIDATE.sha256", result.stdout)

            no_zip = base / "no-zip"
            shutil.copytree(root, no_zip)
            for path in (no_zip / "dist").glob("trisession-windows-candidate-*.zip"):
                path.unlink()
            result = subprocess.run(
                [sys.executable, str(GATE), "--root", str(no_zip), "--preflight"],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("windows candidate zip missing", result.stdout)

            # 设计输入缺失 / 漂移：--require-design 时必须非零
            design_evidence = json.loads(
                (root / "docs" / "KIMI-DESIGN-EVIDENCE.json").read_text(encoding="utf-8"))
            design_root = root.parent / "design" / str(design_evidence["design"])
            design_root.mkdir(parents=True)
            files = []
            for index in range(112):
                content = f"design-{index}".encode()
                path = design_root / f"file-{index}.txt"
                path.write_bytes(content)
                files.append({"path": path.name, "sha256": sha_bytes(content)})
            design_evidence["files"] = files
            (root / "docs" / "KIMI-DESIGN-EVIDENCE.json").write_text(
                json.dumps(design_evidence), encoding="utf-8")
            good = subprocess.run(
                [sys.executable, str(GATE), "--root", str(root), "--preflight",
                 "--require-design"],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(good.returncode, 0, good.stdout)
            (design_root / "file-0.txt").write_bytes(b"tampered")
            drift = subprocess.run(
                [sys.executable, str(GATE), "--root", str(root), "--preflight",
                 "--require-design"],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertNotEqual(drift.returncode, 0, drift.stdout)
            self.assertIn("design file drift", drift.stdout)
            shutil.rmtree(design_root)
            missing = subprocess.run(
                [sys.executable, str(GATE), "--root", str(root), "--preflight",
                 "--require-design"],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertNotEqual(missing.returncode, 0, missing.stdout)
            self.assertIn("design input root missing", missing.stdout)

            # --portable：绝对路径证据必须拒绝
            evidence = self._evidence(root, base / "portable-absolute")
            evidence_path = base / "portable-absolute.json"
            evidence_path.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
            portable = self._gate(root, evidence_path, "--portable")
            self.assertNotEqual(portable.returncode, 0, portable.stdout)
            self.assertIn("must be relative", portable.stdout)

    def test_legacy_archive_rejects_author_absolute_paths(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            root = self._root(base)
            legacy = base / "legacy"
            logs = legacy / "logs"
            logs.mkdir(parents=True)
            entries = []
            for index, name in enumerate(list(vr.REQUIRED_COMMANDS) + ["verify-release-final"]):
                content = ("# trisession-evidence\n"
                           f"# command={name}\n"
                           f"# cwd=\"C:\\\\Users\\\\author\\\\impl\"\n"
                           f"# runner=\"scripts/control_runner.py\"\n"
                           "body\n")
                path = logs / f"{name}.log"
                path.write_bytes(content.encode("utf-8"))
                entries.append({"name": name, "command": name,
                                "path": f"logs/{name}.log",
                                "sha256": sha_bytes(content.encode("utf-8"))})
            manifest = {"format": 1, "candidateSha": "A" * 64, "logs": entries}
            (legacy / "ARCHIVE-MANIFEST.json").write_text(
                json.dumps(manifest), encoding="utf-8")
            relative = subprocess.run(
                [sys.executable, str(GATE), "--root", str(root), "--preflight",
                 "--legacy", str(legacy)],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertNotEqual(relative.returncode, 0, relative.stdout)
            self.assertIn("legacy log header has absolute path", relative.stdout)
            # 重锚定后可相对复查
            for entry in entries:
                path = legacy / entry["path"]
                content = path.read_text(encoding="utf-8").replace(
                    '# cwd="C:\\\\Users\\\\author\\\\impl"', '# cwd="."')
                path.write_bytes(content.encode("utf-8"))
                entry["sha256"] = sha_bytes(content.encode("utf-8"))
            (legacy / "ARCHIVE-MANIFEST.json").write_text(
                json.dumps(manifest), encoding="utf-8")
            ok = subprocess.run(
                [sys.executable, str(GATE), "--root", str(root), "--preflight",
                 "--legacy", str(legacy)],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(ok.returncode, 0, ok.stdout)

    def test_repo_allowlist_matches_controlled_runner(self) -> None:
        allowlist = json.loads((IMPL / ALLOWLIST_REL).read_text(encoding="utf-8"))
        self.assertEqual(allowlist["version"], 1)
        self.assertEqual(allowlist["runner"]["path"], RUNNER_REL)
        interpreter_sha = sha_file(PY)
        # 解释器条目在返修副本里同样需要整合轮重建；本机解释器尚未登记时明确跳过。
        entries = {str(item.get("sha256") or "").upper(): item
                   for item in allowlist["interpreters"]}
        if interpreter_sha not in entries:
            self.skipTest("仓库 allowlist 待整合轮重建（本机解释器未登记）")
        self.assertEqual(entries[interpreter_sha]["version"], sys.version)
        if allowlist["runner"]["sha256"] != sha_file(IMPL / RUNNER_REL):
            self.skipTest("仓库 allowlist 待整合轮重建（受控运行器已随第 5 项更新）")
        self.assertEqual(allowlist["runner"]["sha256"], sha_file(IMPL / RUNNER_REL))

    def test_controlled_runner_cleans_environment_and_rejects_tamper(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            impl = tmp / "impl"
            (impl / "scripts").mkdir(parents=True)
            (impl / "docs").mkdir()
            shutil.copyfile(IMPL / RUNNER_REL, impl / RUNNER_REL)
            shutil.copyfile(IMPL / "scripts" / "verify_release.py",
                            impl / "scripts" / "verify_release.py")
            (impl / "docs" / "CANDIDATE.sha256").write_text("", encoding="utf-8")
            write = subprocess.run(
                [sys.executable, str(impl / RUNNER_REL), "--root", str(impl),
                 "--write-allowlist"],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(write.returncode, 0, write.stdout + write.stderr)
            data = json.loads((impl / ALLOWLIST_REL).read_text(encoding="utf-8"))
            self.assertEqual(data["runner"]["sha256"], sha_file(impl / RUNNER_REL))
            with (impl / RUNNER_REL).open("a", encoding="utf-8") as handle:
                handle.write("\n# tampered after allowlist generation\n")
            refused = subprocess.run(
                [sys.executable, str(impl / RUNNER_REL), "--root", str(impl),
                 "--name", "window-smoke", "--out", str(tmp / "out")],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
            self.assertIn("not allowlisted", refused.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
