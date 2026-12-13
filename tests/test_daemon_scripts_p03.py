from __future__ import annotations

from pathlib import Path
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
START_SCRIPT = REPO / "scripts" / "start_teamupd.ps1"
STOP_SCRIPT = REPO / "scripts" / "stop_teamupd.ps1"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")
AST_PARSER = r"""
$Path = $env:P03_SCRIPT_TO_PARSE
$tokens = $null
$errors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile(
    $Path,
    [ref]$tokens,
    [ref]$errors
)
if ($errors.Count -gt 0) {
    foreach ($parseError in $errors) {
        [Console]::Error.WriteLine($parseError.ToString())
    }
    exit 1
}
"""


class TestDaemonScriptsP03(unittest.TestCase):
    def assert_valid_powershell(self, script: Path) -> None:
        if POWERSHELL is None:
            self.skipTest("Windows PowerShell is required for AST validation")
        result = subprocess.run(
            [
                POWERSHELL,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                AST_PARSER,
            ],
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="replace",
            timeout=30,
            check=False,
            env={**os.environ, "P03_SCRIPT_TO_PARSE": str(script)},
        )
        self.assertEqual(
            result.returncode,
            0,
            f"{script.name} has PowerShell syntax errors:\n{result.stdout}\n{result.stderr}",
        )

    def test_start_script_has_zero_syntax_errors(self) -> None:
        self.assert_valid_powershell(START_SCRIPT)

    def test_stop_script_has_zero_syntax_errors(self) -> None:
        self.assert_valid_powershell(STOP_SCRIPT)

    def test_start_parameters_and_user_startup_registration(self) -> None:
        source = START_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("[string]$DataDir = ''", source)
        self.assertIn("TEAMUP_DATA_ROOT", source)
        self.assertIn(".teamup\\data", source)
        self.assertIn("[int]$Port = 8766", source)
        for name in ("OpenBrowser", "InstallStartup", "RemoveStartup"):
            self.assertIn(f"[switch]${name}", source)
        self.assertIn(
            "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run",
            source,
        )
        self.assertIn("$runName = 'TeamUpV030Daemon'", source)
        self.assertIn("New-ItemProperty", source)
        self.assertIn("Remove-ItemProperty", source)

    def test_detached_creation_precedes_hidden_process_fallback(self) -> None:
        source = START_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("Invoke-CimMethod -ClassName Win32_Process -MethodName Create", source)
        self.assertIn("$env:PYTHONPATH", source)
        self.assertIn("-RedirectStandardOutput $outLog", source)
        self.assertIn("-RedirectStandardError $errLog", source)
        self.assertIn("-WindowStyle Hidden", source)
        self.assertLess(
            source.index("Invoke-CimMethod -ClassName Win32_Process"),
            source.index("$proc = Start-Process -FilePath"),
        )

    def test_stop_waits_up_to_five_seconds_for_port_release(self) -> None:
        source = STOP_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("[Diagnostics.Stopwatch]::StartNew()", source)
        self.assertIn("$stopwatch.ElapsedMilliseconds -lt 5000", source)
        self.assertIn("[Math]::Min(250, $remainingMilliseconds)", source)
        self.assertIn("Get-NetTCPConnection", source)
        self.assertIn("127.0.0.1:$Port", source)

    def test_port_owner_identification_requires_teamupd_module(self) -> None:
        for script in (START_SCRIPT, STOP_SCRIPT):
            source = script.read_text(encoding="utf-8")
            self.assertIn("function Test-TeamUpDaemonProcess", source)
            self.assertIn("-m\\s+", source)
            self.assertNotIn("-like '*teamupd*'", source)

    def test_scripts_do_not_use_powershell_7_only_operators(self) -> None:
        source = START_SCRIPT.read_text(encoding="utf-8") + STOP_SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("&&", source)
        self.assertNotIn("??", source)

    def test_publish_cli_session_writes_shim_before_session_marker(self) -> None:
        if str(REPO / "src") not in sys.path:
            sys.path.insert(0, str(REPO / "src"))
        from teamupd import daemon as daemon_mod

        with tempfile.TemporaryDirectory() as tmp:
            replaced: list[str] = []
            real_replace = os.replace

            def _spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
                replaced.append(Path(dst).name)
                real_replace(src, dst)

            with patch.dict(os.environ, {"LOCALAPPDATA": tmp}), patch.object(os, "replace", side_effect=_spy_replace):
                daemon_mod._publish_cli_session_and_shim(repo_root=REPO, port=18766, cli_token="a" * 64)

            self.assertEqual(replaced, ["teamup.cmd", "cli-session.json"])

    def test_existing_listener_and_cold_start_require_complete_cli_session_and_shim(self) -> None:
        if POWERSHELL is None:
            self.skipTest("Windows PowerShell is required for start_teamupd.ps1 tests")

        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_repo = tmp_path / "repo"
            fake_pkg = fake_repo / "src" / "teamupd"
            fake_pkg.mkdir(parents=True)
            (fake_pkg / "__init__.py").write_text('VERSION = "0.3.1"\n', encoding="utf-8")
            # Stub teamupd daemon: serves /api/cli/proof with HMAC matching STUB_TOKEN,
            # optionally pauses on STUB_BARRIER_FILE before serve_forever (simulating slow recovery),
            # and optionally writes cli-session.json ONLY (no teamup.cmd).
            (fake_pkg / "__main__.py").write_text(
                "import hashlib, hmac, http.server, json, os, sys, time, urllib.parse\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "port = int(args[args.index('--port') + 1])\n"
                "token = os.environ.get('STUB_TOKEN', 'b' * 64)\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                "    protocol_version = 'HTTP/1.1'\n"
                "    def log_message(self, *a): pass\n"
                "    def do_GET(self):\n"
                "        u = urllib.parse.urlsplit(self.path)\n"
                "        qs = urllib.parse.parse_qs(u.query)\n"
                "        if u.path == '/api/cli/proof':\n"
                "            ch = (qs.get('challenge') or [''])[0]\n"
                "            proof = hmac.new(token.encode('ascii'), ('teamup.cli_session.v1:' + ch).encode('ascii'), hashlib.sha256).hexdigest()\n"
                "            body = json.dumps({'ok': True, 'proof': proof}).encode('utf-8')\n"
                "        else:\n"
                "            body = json.dumps({'ok': True, 'statusCard': {'servicesOk': True}}).encode('utf-8')\n"
                "        self.send_response(200)\n"
                "        self.send_header('Content-Type', 'application/json')\n"
                "        self.send_header('Content-Length', str(len(body)))\n"
                "        self.end_headers()\n"
                "        self.wfile.write(body)\n"
                "class S(http.server.HTTPServer):\n"
                "    request_queue_size = 64\n"
                "srv = S(('127.0.0.1', port), H)\n"
                "if os.environ.get('STUB_WRITE_SESSION_ONLY') == '1':\n"
                "    d = Path(os.environ['LOCALAPPDATA']) / 'TeamUp'\n"
                "    d.mkdir(parents=True, exist_ok=True)\n"
                "    (d / 'cli-session.json').write_text(json.dumps({\n"
                "        'schema': 'teamup.cli_session.v1', 'port': port, 'pid': os.getpid(), 'token': token\n"
                "    }), encoding='utf-8')\n"
                "barrier = os.environ.get('STUB_BARRIER_FILE')\n"
                "if barrier:\n"
                "    bp = Path(barrier)\n"
                "    while not bp.exists():\n"
                "        time.sleep(0.05)\n"
                "srv.serve_forever()\n",
                encoding="utf-8",
            )
            scripts_copy = fake_repo / "scripts"
            scripts_copy.mkdir(parents=True)
            copied_start = scripts_copy / "start_teamupd.ps1"
            shutil.copyfile(START_SCRIPT, copied_start)
            shutil.copyfile(REPO / "scripts" / "teamup_cli.py", scripts_copy / "teamup_cli.py")

            # Case 1: Existing teamupd listener without valid cli-session.json / teamup.cmd MUST fail non-zero:
            # 1a) missing files, 1b) invalid sessions (uppercase schema / float port / trailing newline token),
            # 1c) dummy shim missing teamup_cli.py,
            # 1d) real published session+shim -> exits 0, CLI handshake succeeds, AND desktop warm-start
            #     succeeds even when TEAMUP_DATA_ROOT points to a non-existent drive Z:\!
            local_app_1 = tmp_path / "local1"
            local_app_1.mkdir()
            data_1 = tmp_path / "data1"
            port_1 = _free_port()
            stub_token = "b" * 64
            env_1 = {
                **os.environ,
                "LOCALAPPDATA": str(local_app_1),
                "PYTHONPATH": str(fake_repo / "src"),
                "STUB_TOKEN": stub_token,
            }
            existing = subprocess.Popen(
                [sys.executable, "-B", "-m", "teamupd", "--data-dir", str(data_1), "--port", str(port_1)],
                env=env_1,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                # Wait until stub is listening
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        with socket.create_connection(("127.0.0.1", port_1), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.1)

                # 1a) Missing cli-session.json / teamup.cmd -> must fail non-zero
                r_missing = subprocess.run(
                    [
                        POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(copied_start), "-Port", str(port_1), "-DataDir", str(data_1),
                    ],
                    capture_output=True, text=True, encoding="mbcs", errors="replace", timeout=30, env=env_1,
                )
                self.assertNotEqual(r_missing.returncode, 0, r_missing.stdout + r_missing.stderr)

                # 1a-desktop) launch_workbench.pyw must NOT bypass PS gate just because TCP port is listening
                import importlib.machinery
                import importlib.util
                lw_copy = scripts_copy / "launch_workbench.pyw"
                shutil.copyfile(REPO / "scripts" / "launch_workbench.pyw", lw_copy)
                loader = importlib.machinery.SourceFileLoader("test_launch_workbench_mod", str(lw_copy))
                spec = importlib.util.spec_from_loader(loader.name, loader)
                assert spec is not None
                lw_mod = importlib.util.module_from_spec(spec)
                loader.exec_module(lw_mod)
                opened_urls: list[str] = []
                shown_errors: list[tuple[str, str]] = []
                with (
                    patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_1), "TEAMUP_DATA_ROOT": str(data_1)}),
                    patch.object(lw_mod, "DEFAULT_PORT", port_1),
                    patch.object(lw_mod.webbrowser, "open", side_effect=lambda u: opened_urls.append(u)),
                    patch.object(lw_mod, "_show_error", side_effect=lambda t, m: shown_errors.append((t, m))),
                ):
                    rc_lw = lw_mod.main()
                self.assertEqual(rc_lw, 1)
                self.assertEqual(opened_urls, [])
                self.assertTrue(shown_errors)

                # 1b) Codex R3 P2-3: Uppercase schema, float JSON port, trailing newline token must ALL fail
                # identically in both start_teamupd.ps1 and teamup_cli.py
                if str(REPO / "src") not in sys.path:
                    sys.path.insert(0, str(REPO / "src"))
                if str(REPO) not in sys.path:
                    sys.path.insert(0, str(REPO))
                from teamupd import daemon as daemon_mod
                import scripts.teamup_cli as cli_mod

                with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_1)}), patch.object(os, "getpid", return_value=existing.pid):
                    daemon_mod._publish_cli_session_and_shim(repo_root=REPO, port=port_1, cli_token=stub_token)

                sess_path = local_app_1 / "TeamUp" / "cli-session.json"
                bad_sessions = [
                    json.dumps({"schema": "TEAMUP.CLI_SESSION.V1", "port": port_1, "pid": existing.pid, "token": stub_token}),
                    f'{{"schema":"teamup.cli_session.v1","port":{port_1}.0,"pid":{existing.pid},"token":"{stub_token}"}}',
                    json.dumps({"schema": "teamup.cli_session.v1", "port": port_1, "pid": existing.pid, "token": stub_token + "\n"}),
                ]
                for idx, raw_bad in enumerate(bad_sessions):
                    sess_path.write_text(raw_bad, encoding="utf-8")
                    with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_1)}):
                        self.assertEqual(cli_mod.probe_cli_ready(existing.pid, port_1, 0.5), "not_ready", f"bad_session[{idx}]")
                        with self.assertRaises(cli_mod.CliError):
                            cli_mod.Workbench.__new__(cli_mod.Workbench)._reload_session()
                # Also verify full PS launcher rejects the last bad session (trailing newline token)
                r_bad_tok = subprocess.run(
                    [
                        POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(copied_start), "-Port", str(port_1), "-DataDir", str(data_1),
                    ],
                    capture_output=True, text=True, encoding="mbcs", errors="replace", timeout=30, env=env_1,
                )
                self.assertNotEqual(r_bad_tok.returncode, 0, r_bad_tok.stdout + r_bad_tok.stderr)

                # 1c) Valid 64-hex session, but dummy @echo off shim lacking teamup_cli.py -> must fail non-zero
                with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_1)}), patch.object(os, "getpid", return_value=existing.pid):
                    daemon_mod._publish_cli_session_and_shim(repo_root=REPO, port=port_1, cli_token=stub_token)
                (local_app_1 / "TeamUp" / "teamup.cmd").write_text("@echo off\r\n", encoding="utf-8")
                r_dummy_shim = subprocess.run(
                    [
                        POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(copied_start), "-Port", str(port_1), "-DataDir", str(data_1),
                    ],
                    capture_output=True, text=True, encoding="mbcs", errors="replace", timeout=30, env=env_1,
                )
                self.assertNotEqual(r_dummy_shim.returncode, 0, r_dummy_shim.stdout + r_dummy_shim.stderr)

                # 1d) Real published session + shim -> launcher exits 0, real CLI HMAC handshake succeeds,
                # AND desktop warm-start with non-existent Z:\ DataDir returns 0 and opens browser!
                with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_1)}), patch.object(os, "getpid", return_value=existing.pid):
                    daemon_mod._publish_cli_session_and_shim(repo_root=REPO, port=port_1, cli_token=stub_token)
                r_ok = subprocess.run(
                    [
                        POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(copied_start), "-Port", str(port_1), "-DataDir", str(data_1),
                    ],
                    capture_output=True, text=True, encoding="mbcs", errors="replace", timeout=30, env=env_1,
                )
                self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
                with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_1)}):
                    wb = cli_mod.Workbench()
                    st = wb.call("/api/ops/status")
                self.assertTrue(st["ok"])

                # Codex R3 P2-2: Warm-start desktop launcher must NOT fail on unused Z:\ DataDir
                opened_urls.clear()
                shown_errors.clear()
                with (
                    patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_1), "TEAMUP_DATA_ROOT": r"Z:\nonexistent-teamup-data"}),
                    patch.object(lw_mod, "DEFAULT_PORT", port_1),
                    patch.object(lw_mod.webbrowser, "open", side_effect=lambda u: opened_urls.append(u)),
                    patch.object(lw_mod, "_show_error", side_effect=lambda t, m: shown_errors.append((t, m))),
                ):
                    rc_warm = lw_mod.main()
                self.assertEqual(rc_warm, 0, shown_errors)
                self.assertEqual(opened_urls, [f"http://127.0.0.1:{port_1}/"])
                self.assertEqual(shown_errors, [])

                # Codex R4 P2: Warm-start (both desktop launch_workbench.pyw AND direct start_teamupd.ps1)
                # must succeed with real HMAC proof even when PATH contains ONLY Windows/PowerShell dirs (no python!)
                win_root = os.environ.get("SystemRoot") or r"C:\Windows"
                minimal_path = os.pathsep.join([
                    str(Path(win_root) / "System32"),
                    str(Path(win_root) / "System32" / "WindowsPowerShell" / "v1.0"),
                ])
                env_no_py = {**env_1, "PATH": minimal_path}
                r_direct_no_py = subprocess.run(
                    [
                        POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(copied_start), "-Port", str(port_1), "-DataDir", str(data_1),
                    ],
                    capture_output=True, text=True, encoding="mbcs", errors="replace", timeout=30, env=env_no_py,
                )
                self.assertEqual(r_direct_no_py.returncode, 0, r_direct_no_py.stdout + r_direct_no_py.stderr)

                opened_urls.clear()
                shown_errors.clear()
                with (
                    patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_1), "TEAMUP_DATA_ROOT": str(data_1), "PATH": minimal_path}),
                    patch.object(lw_mod, "DEFAULT_PORT", port_1),
                    patch.object(lw_mod.webbrowser, "open", side_effect=lambda u: opened_urls.append(u)),
                    patch.object(lw_mod, "_show_error", side_effect=lambda t, m: shown_errors.append((t, m))),
                ):
                    rc_no_py = lw_mod.main()
                self.assertEqual(rc_no_py, 0, shown_errors)
                self.assertEqual(opened_urls, [f"http://127.0.0.1:{port_1}/"])
                self.assertEqual(shown_errors, [])
            finally:
                existing.terminate()
                try:
                    existing.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    existing.kill()

            # Case 1e (Codex R3 P1): Daemon has bound port AND published complete matching session+shim,
            # but is paused in synchronous recovery BEFORE serve_forever(). Launcher MUST NOT exit 0
            # AND MUST NOT kill the recovering daemon; once recovery finishes, launcher returns 0 & HTTP 200!
            local_app_rec = tmp_path / "local_rec"
            local_app_rec.mkdir()
            data_rec = tmp_path / "data_rec"
            port_rec = _free_port()
            barrier_file = tmp_path / "release_recovery.flag"
            rec_token = "c" * 64
            env_rec = {
                **os.environ,
                "LOCALAPPDATA": str(local_app_rec),
                "PYTHONPATH": str(fake_repo / "src"),
                "STUB_TOKEN": rec_token,
                "STUB_BARRIER_FILE": str(barrier_file),
            }
            rec_proc = subprocess.Popen(
                [sys.executable, "-B", "-m", "teamupd", "--data-dir", str(data_rec), "--port", str(port_rec)],
                env=env_rec,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        with socket.create_connection(("127.0.0.1", port_rec), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.1)
                with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_rec)}), patch.object(os, "getpid", return_value=rec_proc.pid):
                    daemon_mod._publish_cli_session_and_shim(repo_root=REPO, port=port_rec, cli_token=rec_token)

                # While blocked before serve_forever(): probe returns 'recovering', launcher returns non-zero,
                # and recovering daemon stays ALIVE.
                with patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_rec)}):
                    self.assertEqual(cli_mod.probe_cli_ready(rec_proc.pid, port_rec, 0.4), "recovering")
                r_rec = subprocess.run(
                    [
                        POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(copied_start), "-Port", str(port_rec), "-DataDir", str(data_rec),
                    ],
                    capture_output=True, text=True, encoding="mbcs", errors="replace", timeout=30, env=env_rec,
                )
                self.assertNotEqual(r_rec.returncode, 0, r_rec.stdout + r_rec.stderr)
                self.assertIsNone(rec_proc.poll(), "recovering daemon must not be killed")

                # Release recovery barrier -> serve_forever() begins -> launcher returns 0 & HTTP 200 succeeds
                barrier_file.write_text("go", encoding="utf-8")
                r_rec_ok = subprocess.run(
                    [
                        POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(copied_start), "-Port", str(port_rec), "-DataDir", str(data_rec),
                    ],
                    capture_output=True, text=True, encoding="mbcs", errors="replace", timeout=30, env=env_rec,
                )
                self.assertEqual(r_rec_ok.returncode, 0, r_rec_ok.stdout + r_rec_ok.stderr)
                import urllib.request
                with urllib.request.urlopen(f"http://127.0.0.1:{port_rec}/", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                rec_proc.terminate()
                try:
                    rec_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    rec_proc.kill()

            # Case 2: Cold start where daemon writes cli-session.json with matching PID
            # but teamup.cmd shim is NOT published MUST fail non-zero.
            local_app_2 = tmp_path / "local2"
            local_app_2.mkdir()
            data_2 = tmp_path / "data2"
            port_2 = _free_port()
            env_2 = {**os.environ, "LOCALAPPDATA": str(local_app_2), "STUB_WRITE_SESSION_ONLY": "1"}
            r_no_shim = subprocess.run(
                [
                    POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(copied_start), "-Port", str(port_2), "-DataDir", str(data_2),
                ],
                capture_output=True, text=True, encoding="mbcs", errors="replace", timeout=40, env=env_2,
            )
            self.assertNotEqual(r_no_shim.returncode, 0, r_no_shim.stdout + r_no_shim.stderr)


if __name__ == "__main__":
    unittest.main()
