"""Offline unit tests for v0.8.6 Gemini Web remote MCP setup wizard.

No network, no real Docker, and no real Tailscale calls are made: every probe is
either injected or patched with deterministic stdlib mocks.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd import remote_mcp_setup as setup

SECRET_SENTINELS = (
    "cid-SECRET-abc123",
    "cs-SECRET-def456",
    "pin-SECRET-ghi789",
    "hash-SECRET-jkl012",
    "salt-SECRET-mno345",
    "tok-SECRET-pqr678",
    "key-SECRET-stu901",
)


def _write_config(data_dir: Path, payload: object) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / setup.CONFIG_FILENAME
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _green_config(data_dir: Path, public_url: str = "https://demo-machine.tail12345.ts.net") -> None:
    _write_config(
        data_dir,
        {
            "publicUrl": public_url,
            "clientId": "test-client-id",
            "clientSecret": "test-client-secret-placeholder",
            "adminPin": "12345678",
        },
    )


def _green_tailscale(port: int = 8767, dns: str = "demo-machine.tail12345.ts.net") -> dict[str, object]:
    return {
        "installed": True,
        "loggedIn": True,
        "dnsName": dns,
        "funnelActive": True,
        "funnelTarget": f"http://127.0.0.1:{port}",
    }


def _green_docker() -> dict[str, object]:
    return {"installed": True, "daemonReady": True, "imageReady": True}


def _green_gateway(port: int = 8767) -> dict[str, object]:
    return {
        "ok": True,
        "listening": True,
        "status": 200,
        "url": f"http://127.0.0.1:{port}/.well-known/oauth-protected-resource",
    }


def _no_verify_image_env() -> mock._patch_dict:
    return mock.patch.dict(
        os.environ,
        {"TEAMUP_MCP_VERIFY_IMAGE": "", "TEAMUP_DOCKER_VERIFY_IMAGE": ""},
        clear=False,
    )


def _write_auth_store(data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / setup.AUTH_STORE_FILENAME
    path.write_text(
        json.dumps(
            {
                "schema": "teamup.remote_mcp_auth.v1",
                "staticClient": {
                    "clientId": "cid-SECRET-abc123",
                    "secretHash": {"alg": "pbkdf2_sha256", "salt": "salt-SECRET-mno345", "hash": "hash-SECRET-jkl012"},
                    "redirectUris": ["https://gemini.google.com/oauth/callback"],
                },
                "pinHash": {"alg": "pbkdf2_sha256", "salt": "s", "hash": "pin-SECRET-ghi789"},
            }
        ),
        encoding="utf-8",
    )
    return path


class TestV086RemoteMcpSetupWizard(unittest.TestCase):
    def test_all_green_ready_structured_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _green_config(data_dir)
            calls: list[int] = []

            def probe_tailscale(port: int) -> dict[str, object]:
                calls.append(port)
                return _green_tailscale(port)

            result = setup.run_setup_wizard(
                port=8767,
                data_dir=data_dir,
                probe_tailscale=probe_tailscale,
                probe_docker=lambda: _green_docker(),
                probe_gateway=lambda port: _green_gateway(port),
            )

            self.assertEqual(calls, [8767])
            self.assertIs(result["ok"], True)
            self.assertIs(result["ready"], True)
            self.assertIs(result["dryRun"], False)
            self.assertEqual(result["port"], 8767)
            self.assertEqual(result["publicUrl"], "https://demo-machine.tail12345.ts.net")
            self.assertEqual(result["mcpUrl"], "https://demo-machine.tail12345.ts.net/mcp")
            self.assertEqual(
                result["oauthDiscoveryUrl"],
                "https://demo-machine.tail12345.ts.net/.well-known/oauth-protected-resource",
            )
            self.assertEqual(result["nextCommands"], [])

            checks = result["checks"]
            self.assertEqual(set(checks.keys()), {"tailscale", "funnel", "config", "docker", "gateway"})
            for name, check in checks.items():
                self.assertIs(check["ok"], True, name)
            self.assertEqual(checks["tailscale"]["dnsName"], "demo-machine.tail12345.ts.net")
            self.assertEqual(checks["tailscale"]["baseUrl"], "https://demo-machine.tail12345.ts.net")
            self.assertEqual(checks["funnel"]["target"], "http://127.0.0.1:8767")
            self.assertEqual(checks["funnel"]["command"], "tailscale funnel --bg http://127.0.0.1:8767")
            self.assertEqual(
                set(checks["config"].keys()),
                {"ok", "configExists", "hasCredentials", "publicUrl"},
            )
            self.assertIs(checks["config"]["configExists"], True)
            self.assertIs(checks["config"]["hasCredentials"], True)
            self.assertEqual(checks["config"]["publicUrl"], "https://demo-machine.tail12345.ts.net")
            self.assertEqual(checks["docker"]["image"], "python:3.12-slim")
            self.assertEqual(
                checks["gateway"]["url"],
                "http://127.0.0.1:8767/.well-known/oauth-protected-resource",
            )

            guide = result["geminiConnectGuide"]
            self.assertEqual(set(guide.keys()), {"en", "zh"})
            for lang in ("en", "zh"):
                self.assertEqual(len(guide[lang]), 3)
                self.assertIn("https://demo-machine.tail12345.ts.net/mcp", guide[lang][1])

            serialized = json.dumps(result, ensure_ascii=False)
            self.assertNotIn("test-client-secret-placeholder", serialized)
            self.assertNotIn("12345678", serialized)

    def test_missing_tailscale_install_login_and_funnel_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _green_config(data_dir)
            result = setup.run_setup_wizard(
                port=8767,
                data_dir=data_dir,
                probe_tailscale=lambda: {"installed": False, "loggedIn": False, "funnelActive": False},
                probe_docker=_green_docker,
                probe_gateway=_green_gateway,
            )
            self.assertIs(result["ok"], False)
            self.assertIs(result["ready"], False)
            ts = result["checks"]["tailscale"]
            funnel = result["checks"]["funnel"]
            self.assertIs(ts["ok"], False)
            self.assertIs(ts["installed"], False)
            self.assertIs(ts["loggedIn"], False)
            self.assertEqual(ts["reason"], "not_installed")
            self.assertEqual(ts["installUrl"], "https://tailscale.com/download")
            self.assertTrue(ts["installCommand"])
            self.assertIn("tailscale", ts["installCommand"].lower())
            self.assertEqual(ts["loginCommand"], "tailscale up")
            self.assertIs(funnel["ok"], False)
            self.assertIs(funnel["active"], False)
            funnel_cmd = "tailscale funnel --bg http://127.0.0.1:8767"
            self.assertEqual(funnel["command"], funnel_cmd)
            self.assertEqual(
                result["nextCommands"],
                [ts["installCommand"], "tailscale up", funnel_cmd],
            )
            self.assertFalse(any("mcp_remote" in cmd or "docker" in cmd for cmd in result["nextCommands"]))

    def test_installed_but_not_logged_in_lists_login_then_funnel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _green_config(data_dir)
            result = setup.run_setup_wizard(
                data_dir=data_dir,
                probe_tailscale=lambda port: {"installed": True, "loggedIn": False, "funnelActive": False},
                probe_docker=_green_docker,
                probe_gateway=_green_gateway,
            )
            self.assertIs(result["checks"]["tailscale"]["ok"], False)
            self.assertEqual(result["checks"]["tailscale"]["reason"], "not_logged_in")
            self.assertEqual(
                result["nextCommands"],
                ["tailscale up", "tailscale funnel --bg http://127.0.0.1:8767"],
            )

    def test_missing_funnel_lists_only_funnel_command_and_keeps_dns_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _green_config(data_dir)
            result = setup.run_setup_wizard(
                port=8767,
                data_dir=data_dir,
                probe_tailscale=lambda: {
                    "installed": True,
                    "loggedIn": True,
                    "dnsName": "funnel-off.tail12345.ts.net",
                    "funnelActive": False,
                },
                probe_docker=_green_docker,
                probe_gateway=_green_gateway,
            )
            self.assertIs(result["ready"], False)
            self.assertIs(result["checks"]["tailscale"]["ok"], True)
            self.assertIs(result["checks"]["funnel"]["ok"], False)
            self.assertEqual(result["checks"]["funnel"]["reason"], "not_configured")
            self.assertEqual(result["mcpUrl"], "https://funnel-off.tail12345.ts.net/mcp")
            self.assertEqual(result["nextCommands"], ["tailscale funnel --bg http://127.0.0.1:8767"])

    def test_missing_config_and_partial_config_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            base_kwargs = {
                "port": 8767,
                "probe_tailscale": _green_tailscale,
                "probe_docker": _green_docker,
                "probe_gateway": _green_gateway,
            }
            missing = setup.run_setup_wizard(data_dir=data_dir, **base_kwargs)
            cfg = missing["checks"]["config"]
            self.assertEqual(
                cfg,
                {
                    "ok": False,
                    "configExists": False,
                    "hasCredentials": False,
                    "publicUrl": "",
                },
            )
            self.assertIs(missing["ready"], False)
            self.assertEqual(
                missing["nextCommands"],
                [f'python -B -m teamupd.mcp_remote init --port 8767 --data-root "{data_dir}"'],
            )

            _write_config(data_dir, {"publicUrl": "https://demo-machine.tail12345.ts.net/"})
            no_creds = setup.run_setup_wizard(data_dir=data_dir, **base_kwargs)
            self.assertEqual(
                no_creds["checks"]["config"],
                {
                    "ok": False,
                    "configExists": True,
                    "hasCredentials": False,
                    "publicUrl": "https://demo-machine.tail12345.ts.net",
                },
            )
            self.assertIs(no_creds["ready"], False)

            _write_config(data_dir, {"clientId": "id", "clientSecret": "secret-value"})
            no_url = setup.run_setup_wizard(data_dir=data_dir, **base_kwargs)
            self.assertEqual(
                no_url["checks"]["config"],
                {
                    "ok": False,
                    "configExists": True,
                    "hasCredentials": True,
                    "publicUrl": "",
                },
            )

            _write_config(data_dir, "{not valid json")
            corrupt = setup.run_setup_wizard(data_dir=data_dir, **base_kwargs)
            self.assertEqual(
                corrupt["checks"]["config"],
                {
                    "ok": False,
                    "configExists": True,
                    "hasCredentials": False,
                    "publicUrl": "",
                },
            )
            self.assertIs(corrupt["ready"], False)

    def test_sibling_auth_store_supplies_credentials_without_leaking_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _write_config(data_dir, {"publicUrl": "https://demo-machine.tail12345.ts.net"})
            auth_store = {
                "schema": "teamup.remote_mcp_auth.v1",
                "staticClient": {
                    "clientId": "cid-SECRET-abc123",
                    "secretHash": {"alg": "pbkdf2_sha256", "salt": "salt-SECRET-mno345", "hash": "hash-SECRET-jkl012"},
                    "redirectUris": ["https://gemini.google.com/oauth/callback"],
                },
                "pinHash": {"alg": "pbkdf2_sha256", "salt": "s", "hash": "pin-SECRET-ghi789"},
            }
            (data_dir / setup.AUTH_STORE_FILENAME).write_text(json.dumps(auth_store), encoding="utf-8")
            result = setup.run_setup_wizard(
                data_dir=data_dir,
                probe_tailscale=_green_tailscale,
                probe_docker=_green_docker,
                probe_gateway=_green_gateway,
            )
            self.assertIs(result["checks"]["config"]["hasCredentials"], True)
            self.assertIs(result["checks"]["config"]["ok"], True)
            self.assertIs(result["ready"], True)
            serialized = json.dumps(result, ensure_ascii=False)
            for sentinel in SECRET_SENTINELS:
                self.assertNotIn(sentinel, serialized)

    def test_missing_docker_and_custom_verify_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _green_config(data_dir)
            with mock.patch.dict(
                os.environ,
                {"TEAMUP_MCP_VERIFY_IMAGE": "teamup/custom-verify:3.12"},
                clear=False,
            ):
                missing_image = setup.run_setup_wizard(
                    data_dir=data_dir,
                    probe_tailscale=_green_tailscale,
                    probe_docker=lambda: {
                        "installed": True,
                        "daemonReady": True,
                        "imageReady": False,
                    },
                    probe_gateway=_green_gateway,
                )
            docker = missing_image["checks"]["docker"]
            self.assertIs(docker["ok"], False)
            self.assertEqual(docker["reason"], "image_missing")
            self.assertEqual(docker["image"], "teamup/custom-verify:3.12")
            self.assertEqual(docker["pullCommand"], "docker pull teamup/custom-verify:3.12")
            self.assertEqual(missing_image["nextCommands"], ["docker pull teamup/custom-verify:3.12"])

            with _no_verify_image_env():
                no_docker = setup.run_setup_wizard(
                    data_dir=data_dir,
                    probe_tailscale=_green_tailscale,
                    probe_docker=lambda: {"installed": False},
                    probe_gateway=_green_gateway,
                )
            docker = no_docker["checks"]["docker"]
            self.assertIs(docker["ok"], False)
            self.assertIs(docker["installed"], False)
            self.assertEqual(docker["reason"], "not_installed")
            self.assertEqual(docker["image"], "python:3.12-slim")
            self.assertEqual(
                no_docker["nextCommands"],
                [docker["installCommand"], "docker pull python:3.12-slim"],
            )

    def test_invalid_verify_image_env_falls_back_to_default(self) -> None:
        with mock.patch.dict(os.environ, {"TEAMUP_MCP_VERIFY_IMAGE": "bad image;rm -rf"}, clear=False):
            self.assertEqual(setup._configured_verify_image(), "python:3.12-slim")
        with mock.patch.dict(os.environ, {"TEAMUP_MCP_VERIFY_IMAGE": "custom/image:1"}, clear=False):
            self.assertEqual(setup._configured_verify_image(), "custom/image:1")

    def test_missing_gateway_lists_only_serve_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _green_config(data_dir)
            result = setup.run_setup_wizard(
                port=8767,
                data_dir=data_dir,
                probe_tailscale=_green_tailscale,
                probe_docker=_green_docker,
                probe_gateway=lambda: {"ok": False, "listening": False, "status": 0},
            )
            self.assertIs(result["ready"], False)
            self.assertIs(result["checks"]["gateway"]["ok"], False)
            self.assertEqual(
                result["nextCommands"],
                [
                    "python -B -m teamupd.mcp_remote serve --port 8767 "
                    f'--public-url https://demo-machine.tail12345.ts.net --data-root "{data_dir}"'
                ],
            )

    def test_custom_public_url_overrides_tailscale_and_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _green_config(data_dir, public_url="https://config-host.example.ts.net")
            result = setup.run_setup_wizard(
                public_url="https://custom-public.example.net/",
                data_dir=data_dir,
                probe_tailscale=lambda: _green_tailscale(dns="tailscale-host.tail12345.ts.net"),
                probe_docker=_green_docker,
                probe_gateway=_green_gateway,
            )
            self.assertIs(result["ready"], True)
            self.assertEqual(result["publicUrl"], "https://custom-public.example.net")
            self.assertEqual(result["mcpUrl"], "https://custom-public.example.net/mcp")
            self.assertEqual(
                result["oauthDiscoveryUrl"],
                "https://custom-public.example.net/.well-known/oauth-protected-resource",
            )
            self.assertEqual(result["checks"]["config"]["publicUrl"], "https://config-host.example.ts.net")
            self.assertIn(
                "https://custom-public.example.net/mcp",
                result["geminiConnectGuide"]["en"][1],
            )
            self.assertIn(
                "https://custom-public.example.net/mcp",
                result["geminiConnectGuide"]["zh"][1],
            )
            self.assertEqual(result["nextCommands"], [])

    def test_next_commands_only_cover_missing_steps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            result = setup.run_setup_wizard(
                port=8767,
                data_dir=data_dir,
                dry_run=True,
                probe_tailscale=_green_tailscale,
                probe_docker=lambda: {"installed": True},
                probe_gateway=_green_gateway,
            )
            self.assertIs(result["dryRun"], True)
            self.assertEqual(
                result["nextCommands"],
                [
                    f'python -B -m teamupd.mcp_remote init --port 8767 --data-root "{data_dir}"',
                    "docker pull python:3.12-slim",
                ],
            )
            self.assertFalse(any("tailscale" in cmd for cmd in result["nextCommands"]))
            self.assertFalse(any("mcp_remote serve" in cmd for cmd in result["nextCommands"]))

    def test_never_leaks_config_secrets_in_result_or_human_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _write_config(
                data_dir,
                {
                    "publicUrl": "https://demo-machine.tail12345.ts.net",
                    "clientId": SECRET_SENTINELS[0],
                    "clientSecret": SECRET_SENTINELS[1],
                    "adminPin": SECRET_SENTINELS[2],
                    "pinHash": {"hash": SECRET_SENTINELS[3], "salt": SECRET_SENTINELS[4]},
                    "accessToken": SECRET_SENTINELS[5],
                    "nested": {"credentials": {"apiKey": SECRET_SENTINELS[6]}},
                },
            )
            result = setup.run_setup_wizard(
                data_dir=data_dir,
                probe_tailscale=_green_tailscale,
                probe_docker=_green_docker,
                probe_gateway=_green_gateway,
            )
            self.assertEqual(
                set(result["checks"]["config"].keys()),
                {"ok", "configExists", "hasCredentials", "publicUrl"},
            )
            self.assertIs(result["checks"]["config"]["hasCredentials"], True)
            outputs = [
                json.dumps(result, ensure_ascii=False, indent=2),
                setup._render_human(result, "en"),
                setup._render_human(result, "zh"),
            ]
            for sentinel in SECRET_SENTINELS:
                for output in outputs:
                    self.assertNotIn(sentinel, output)

            out = io.StringIO()
            with (
                mock.patch.object(setup, "_default_probe_tailscale", _green_tailscale),
                mock.patch.object(setup, "_default_probe_docker", _green_docker),
                mock.patch.object(setup, "_default_probe_gateway", _green_gateway),
                redirect_stdout(out),
            ):
                rc = setup.main(["--json", "--data-dir", str(data_dir)])
            self.assertEqual(rc, 0)
            for sentinel in SECRET_SENTINELS:
                self.assertNotIn(sentinel, out.getvalue())
            parsed = json.loads(out.getvalue())
            self.assertEqual(
                set(parsed["checks"]["config"].keys()),
                {"ok", "configExists", "hasCredentials", "publicUrl"},
            )

    def test_probe_injection_arity_nested_shapes_and_fail_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _green_config(data_dir)
            seen: dict[str, int] = {}

            def zero_arg_docker() -> dict[str, object]:
                return _green_docker()

            def one_arg_gateway(port: int) -> dict[str, object]:
                seen["gateway"] = port
                return _green_gateway(port)

            def nested_tailscale(port: int) -> dict[str, object]:
                seen["tailscale"] = port
                return {
                    "tailscale": {
                        "ok": True,
                        "installed": True,
                        "loggedIn": True,
                        "dnsName": "nested-host.tail12345.ts.net.",
                    },
                    "funnel": {"ok": True, "target": f"http://127.0.0.1:{port}"},
                }

            result = setup.run_setup_wizard(
                port=9123,
                data_dir=data_dir,
                probe_tailscale=nested_tailscale,
                probe_docker=zero_arg_docker,
                probe_gateway=one_arg_gateway,
            )
            self.assertEqual(seen, {"tailscale": 9123, "gateway": 9123})
            self.assertIs(result["ready"], True)
            self.assertEqual(result["checks"]["tailscale"]["dnsName"], "nested-host.tail12345.ts.net")
            self.assertEqual(result["mcpUrl"], "https://nested-host.tail12345.ts.net/mcp")

            def boom(*args: object, **kwargs: object) -> object:
                raise RuntimeError("probe exploded")

            failed = setup.run_setup_wizard(
                port=9123,
                data_dir=data_dir,
                probe_tailscale=boom,
                probe_docker=boom,
                probe_gateway=boom,
            )
            self.assertIs(failed["ok"], False)
            self.assertIs(failed["ready"], False)
            for name in ("tailscale", "funnel", "docker", "gateway"):
                self.assertIs(failed["checks"][name]["ok"], False, name)
            self.assertIs(failed["checks"]["docker"]["installed"], False)

            raw_self_shape = setup.run_setup_wizard(
                port=8767,
                data_dir=data_dir,
                probe_tailscale=lambda: {
                    "Self": {"DNSName": "raw-self.tail12345.ts.net."},
                    "BackendState": "Running",
                    "funnelActive": True,
                },
                probe_docker=lambda: True,
                probe_gateway=lambda: 200,
            )
            self.assertIs(raw_self_shape["checks"]["tailscale"]["ok"], True)
            self.assertEqual(raw_self_shape["checks"]["tailscale"]["dnsName"], "raw-self.tail12345.ts.net")
            self.assertIs(raw_self_shape["checks"]["docker"]["ok"], True)
            self.assertIs(raw_self_shape["checks"]["gateway"]["ok"], True)
            self.assertIs(raw_self_shape["ready"], True)

    def test_default_probes_offline_fail_safe_and_bounded(self) -> None:
        with (
            _no_verify_image_env(),
            mock.patch.object(setup, "_find_executable", return_value=""),
        ):
            ts = setup._default_probe_tailscale(8767)
            self.assertIs(ts["installed"], False)
            self.assertIs(ts["loggedIn"], False)
            self.assertIs(ts["funnelActive"], False)
            docker = setup._default_probe_docker()
            self.assertIs(docker["installed"], False)
            self.assertEqual(docker["image"], "python:3.12-slim")

        with mock.patch.object(setup.urllib.request, "build_opener", side_effect=OSError("offline")):
            gateway = setup._default_probe_gateway(8767)
        self.assertIs(gateway["ok"], False)
        self.assertIs(gateway["listening"], False)
        self.assertEqual(
            gateway["url"],
            "http://127.0.0.1:8767/.well-known/oauth-protected-resource",
        )

    def test_default_tailscale_probe_parses_status_and_funnel_output(self) -> None:
        status_json = json.dumps(
            {
                "BackendState": "Running",
                "Self": {"DNSName": "parsed-host.tail12345.ts.net."},
            }
        )
        funnel_status = (
            "# Funnel on:\n"
            "https://parsed-host.tail12345.ts.net (Funnel on)\n"
            "|-- / proxy http://127.0.0.1:8767\n"
        )

        def fake_run(command: list[str], timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
            self.assertLessEqual(timeout, 5.0)
            if command[1:] == ["status", "--json"]:
                return subprocess.CompletedProcess(command, 0, status_json, "")
            if command[1:] == ["funnel", "status"]:
                return subprocess.CompletedProcess(command, 0, funnel_status, "")
            return subprocess.CompletedProcess(command, 1, "", "")

        with mock.patch.object(setup, "_find_executable", return_value="tailscale"), mock.patch.object(
            setup, "_run_command", side_effect=fake_run
        ):
            result = setup._default_probe_tailscale(8767)
        self.assertIs(result["installed"], True)
        self.assertIs(result["loggedIn"], True)
        self.assertEqual(result["dnsName"], "parsed-host.tail12345.ts.net")
        self.assertEqual(result["baseUrl"], "https://parsed-host.tail12345.ts.net")
        self.assertIs(result["funnelActive"], True)

        needs_login = json.dumps({"BackendState": "NeedsLogin", "Self": {}})
        with mock.patch.object(setup, "_find_executable", return_value="tailscale"), mock.patch.object(
            setup,
            "_run_command",
            return_value=subprocess.CompletedProcess(["tailscale"], 0, needs_login, ""),
        ):
            logged_out = setup._default_probe_tailscale(8767)
        self.assertIs(logged_out["installed"], True)
        self.assertIs(logged_out["loggedIn"], False)
        self.assertIs(logged_out["funnelActive"], False)

    def test_funnel_text_matcher_requires_root_path_and_exact_port(self) -> None:
        header = "https://parsed-host.tail12345.ts.net (Funnel on)\n"
        self.assertTrue(
            setup._funnel_text_targets_loopback(header + "|-- / proxy http://127.0.0.1:8767", 8767)
        )
        self.assertTrue(
            setup._funnel_text_targets_loopback(header + "|-- / proxy http://127.0.0.1:8767\r\n", 8767)
        )
        self.assertTrue(
            setup._funnel_text_targets_loopback(header + "|-- / proxy http://localhost:8767\n", 8767)
        )
        self.assertTrue(
            setup._funnel_text_targets_loopback(header + "|-- / proxy http://[::1]:8767\n", 8767)
        )
        self.assertFalse(
            setup._funnel_text_targets_loopback("|-- / proxy http://127.0.0.1:8767", 8767)
        )
        self.assertFalse(
            setup._funnel_text_targets_loopback(
                "https://parsed-host.tail12345.ts.net (tailnet only)\n"
                "|-- / proxy http://127.0.0.1:8767\n",
                8767,
            )
        )
        self.assertFalse(
            setup._funnel_text_targets_loopback(header + "|-- / proxy http://127.0.0.1:8768\n", 8767)
        )
        self.assertFalse(
            setup._funnel_text_targets_loopback(header + "|-- / proxy http://127.0.0.1:87670", 8767)
        )
        self.assertFalse(
            setup._funnel_text_targets_loopback(header + "|-- /mcp proxy http://127.0.0.1:8767", 8767)
        )
        self.assertFalse(
            setup._funnel_text_targets_loopback(header + "# |-- / proxy http://127.0.0.1:8767", 8767)
        )
        self.assertFalse(setup._funnel_text_targets_loopback("No serve config", 8767))

    def test_run_command_uses_windows_no_window_and_timeout_cap(self) -> None:
        captured: dict[str, object] = {}

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured["command"] = command
            captured.update(kwargs)
            return subprocess.CompletedProcess(command, 0, "ok", "")

        with mock.patch.object(setup.subprocess, "run", side_effect=fake_run):
            proc = setup._run_command(["tailscale", "status", "--json"], timeout=30.0)
        self.assertIsNotNone(proc)
        self.assertEqual(captured["command"], ["tailscale", "status", "--json"])
        self.assertLessEqual(float(captured["timeout"]), 5.0)
        self.assertIs(captured["stdin"], subprocess.DEVNULL)
        self.assertIs(captured["capture_output"], True)
        self.assertIs(captured["check"], False)
        if os.name == "nt":
            self.assertEqual(
                captured["creationflags"],
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )

    def test_gateway_default_probe_accepts_discovery_payload_without_network(self) -> None:
        class _FakeResponse:
            status = 200

            def __enter__(self) -> "_FakeResponse":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def getcode(self) -> int:
                return 200

            def read(self, limit: int = -1) -> bytes:
                return json.dumps(
                    {
                        "resource": "https://demo-machine.tail12345.ts.net/mcp",
                        "authorization_servers": ["https://demo-machine.tail12345.ts.net"],
                        "scopes_supported": ["teamup:worker"],
                    }
                ).encode("utf-8")

        class _FakeOpener:
            def open(self, request: object, timeout: float = 0.0) -> _FakeResponse:
                self.assert_timeout = timeout
                if timeout > 2.0:
                    raise AssertionError("gateway probe timeout must be <= 2s")
                return _FakeResponse()

        with mock.patch.object(
            setup.urllib.request, "build_opener", return_value=_FakeOpener()
        ):
            result = setup._default_probe_gateway(8767)
        self.assertIs(result["ok"], True)
        self.assertIs(result["listening"], True)
        self.assertEqual(result["status"], 200)

    def test_cli_json_exit_code_and_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _green_config(data_dir)
            out = io.StringIO()
            with (
                mock.patch.object(setup, "_default_probe_tailscale", _green_tailscale),
                mock.patch.object(setup, "_default_probe_docker", _green_docker),
                mock.patch.object(setup, "_default_probe_gateway", _green_gateway),
                redirect_stdout(out),
            ):
                rc = setup.main(["--json", "--port", "8767", "--data-dir", str(data_dir)])
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertIs(payload["ok"], True)
            self.assertIs(payload["ready"], True)
            self.assertEqual(payload["mcpUrl"], "https://demo-machine.tail12345.ts.net/mcp")
            self.assertEqual(payload["nextCommands"], [])
            self.assertEqual(len(payload["geminiConnectGuide"]["en"]), 3)
            self.assertEqual(len(payload["geminiConnectGuide"]["zh"]), 3)

    def test_cli_bilingual_human_output_and_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _green_config(data_dir)
            patches = (
                mock.patch.object(setup, "_default_probe_tailscale", _green_tailscale),
                mock.patch.object(setup, "_default_probe_docker", _green_docker),
                mock.patch.object(setup, "_default_probe_gateway", _green_gateway),
            )
            with patches[0], patches[1], patches[2]:
                out_en = io.StringIO()
                with redirect_stdout(out_en):
                    rc_en = setup.main(["--lang", "en", "--data-dir", str(data_dir)])
                out_zh = io.StringIO()
                with redirect_stdout(out_zh):
                    rc_zh = setup.main(["--lang", "zh", "--data-dir", str(data_dir)])
            self.assertEqual(rc_en, 0)
            self.assertEqual(rc_zh, 0)
            en_text = out_en.getvalue()
            zh_text = out_zh.getvalue()
            self.assertIn("Remote MCP Setup Wizard", en_text)
            self.assertIn("Ready: yes", en_text)
            self.assertIn("Gemini Web connect guide:", en_text)
            self.assertIn("1. Open https://gemini.google.com/customize/connectors", en_text)
            self.assertIn("/mcp", en_text)
            self.assertIn("配置向导", zh_text)
            self.assertIn("就绪：是", zh_text)
            self.assertIn("Gemini 网页端接入指南：", zh_text)
            self.assertIn("1. 打开 https://gemini.google.com/customize/connectors", zh_text)
            self.assertIn("下一步命令：", zh_text)

    def test_cli_not_ready_exit_code_one_and_dry_run_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _green_config(data_dir)
            with (
                mock.patch.object(
                    setup,
                    "_default_probe_tailscale",
                    lambda port: {"installed": False, "loggedIn": False, "funnelActive": False},
                ),
                mock.patch.object(setup, "_default_probe_docker", _green_docker),
                mock.patch.object(setup, "_default_probe_gateway", _green_gateway),
            ):
                out_zh = io.StringIO()
                with redirect_stdout(out_zh):
                    rc_zh = setup.main(["--lang", "zh", "--dry-run", "--data-dir", str(data_dir)])
                out_json = io.StringIO()
                with redirect_stdout(out_json):
                    rc_json = setup.main(["--json", "--dry-run", "--data-dir", str(data_dir)])
            self.assertEqual(rc_zh, 1)
            self.assertEqual(rc_json, 1)
            zh_text = out_zh.getvalue()
            self.assertIn("演练模式", zh_text)
            self.assertIn("就绪：否", zh_text)
            self.assertIn("tailscale funnel --bg http://127.0.0.1:8767", zh_text)
            payload = json.loads(out_json.getvalue())
            self.assertIs(payload["ready"], False)
            self.assertIs(payload["dryRun"], True)
            self.assertIn("tailscale funnel --bg http://127.0.0.1:8767", payload["nextCommands"])

    def test_cli_default_data_root_from_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ,
            {"TEAMUP_DATA_ROOT": tmp, "TEAMUP_MCP_VERIFY_IMAGE": ""},
            clear=False,
        ):
            _green_config(Path(tmp))
            out = io.StringIO()
            with (
                mock.patch.object(setup, "_default_probe_tailscale", _green_tailscale),
                mock.patch.object(setup, "_default_probe_docker", _green_docker),
                mock.patch.object(setup, "_default_probe_gateway", _green_gateway),
                redirect_stdout(out),
            ):
                rc = setup.main(["--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertIs(payload["checks"]["config"]["configExists"], True)
            self.assertIs(payload["ready"], True)

    def test_cli_invalid_arguments_return_exit_code_two(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            rc_public = setup.main(["--public-url", "http://insecure.example.com"])
        self.assertEqual(rc_public, 2)
        self.assertIn("Invalid --public-url", err.getvalue())

        err = io.StringIO()
        with redirect_stderr(err):
            rc_port = setup.main(["--port", "70000"])
        self.assertEqual(rc_port, 2)

        with self.assertRaises(ValueError):
            setup.run_setup_wizard(port=0)

    def test_real_auth_store_only_ready_with_tailscale_dns_or_public_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _write_auth_store(data_dir)
            result = setup.run_setup_wizard(
                data_dir=data_dir,
                probe_tailscale=_green_tailscale,
                probe_docker=_green_docker,
                probe_gateway=_green_gateway,
            )
            self.assertIs(result["ready"], True)
            self.assertIs(result["checks"]["config"]["ok"], True)
            self.assertIs(result["checks"]["config"]["configExists"], True)
            self.assertIs(result["checks"]["config"]["hasCredentials"], True)
            self.assertEqual(result["publicUrl"], "https://demo-machine.tail12345.ts.net")
            self.assertEqual(result["nextCommands"], [])

            out = io.StringIO()
            with (
                mock.patch.object(setup, "_default_probe_tailscale", _green_tailscale),
                mock.patch.object(setup, "_default_probe_docker", _green_docker),
                mock.patch.object(setup, "_default_probe_gateway", _green_gateway),
                redirect_stdout(out),
            ):
                rc = setup.main(["--json", "--data-dir", str(data_dir)])
            self.assertEqual(rc, 0)
            self.assertIs(json.loads(out.getvalue())["ready"], True)

            offline_ts = {"installed": False, "loggedIn": False, "funnelActive": False}
            by_flag = setup.run_setup_wizard(
                public_url="https://custom.example.ts.net",
                data_dir=data_dir,
                probe_tailscale=lambda: offline_ts,
                probe_docker=_green_docker,
                probe_gateway=_green_gateway,
            )
            self.assertIs(by_flag["checks"]["config"]["ok"], True)
            self.assertEqual(by_flag["publicUrl"], "https://custom.example.ts.net")

            unresolvable = setup.run_setup_wizard(
                data_dir=data_dir,
                probe_tailscale=lambda: offline_ts,
                probe_docker=_green_docker,
                probe_gateway=_green_gateway,
            )
            self.assertIs(unresolvable["checks"]["config"]["ok"], False)
            self.assertIs(unresolvable["ready"], False)

    def test_strict_public_url_and_dns_validation(self) -> None:
        bad_urls = (
            "https://evil.ts.net/$(whoami)",
            "http://127.0.0.1:8767",
            "http://localhost:8767",
            "https://evil.ts.net/\r\nX-Inject: 1",
            "\r\nhttps://evil.ts.net",
            "https://evil.ts.net\n",
            "https://evil.ts.net/path",
            "https://evil.ts.net?x=1",
            "https://evil.ts.net#frag",
            "https://user:pass@evil.ts.net",
            "https://evil.ts.net/`id`",
            "https://evil.ts.net:443;whoami",
        )
        for bad in bad_urls:
            self.assertEqual(setup._normalize_public_url(bad), "", bad)
        self.assertEqual(
            setup._normalize_public_url("https://Demo.Ts.net.:443/"),
            "https://demo.ts.net",
        )
        for bad_dns in ("evil.ts.net;id", "evil.ts.net$(id)", "evil.ts.net`id`", "bad_host.ts.net", "a b.ts.net"):
            self.assertEqual(setup._clean_dns_name(bad_dns), "", bad_dns)
        self.assertEqual(setup._clean_dns_name("Demo-Machine.ts.net."), "demo-machine.ts.net")

        for bad in ("https://evil.ts.net/$(whoami)", "http://127.0.0.1:8767", "https://x.ts.net/\r\n"):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = setup.main(["--public-url", bad])
            self.assertEqual(rc, 2, bad)

    def test_next_commands_escape_data_root_shell_metacharacters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            base = Path(tmp)
            weird_dir = base / 'evil"$(whoami)`id`&root'
            result = setup.run_setup_wizard(
                public_url="https://safe.example.ts.net",
                data_dir=weird_dir,
                probe_tailscale=lambda: {"installed": False, "loggedIn": False, "funnelActive": False},
                probe_docker=lambda: {"installed": True},
                probe_gateway=lambda: {"ok": False},
            )
            joined = "\n".join(result["nextCommands"])
            self.assertNotIn('"$(whoami)', joined)
            self.assertIn('--data-root "', joined)
            self.assertIn('\\"', joined)
            for cmd in result["nextCommands"]:
                if "--public-url" in cmd:
                    self.assertIn("--public-url https://safe.example.ts.net", cmd)

    def test_docker_verify_image_env_priority_and_fallback(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "TEAMUP_DOCKER_VERIFY_IMAGE": "registry.example/verify:1",
                "TEAMUP_MCP_VERIFY_IMAGE": "legacy/image:2",
            },
            clear=False,
        ):
            self.assertEqual(setup._configured_verify_image(), "registry.example/verify:1")
        with mock.patch.dict(
            os.environ,
            {"TEAMUP_DOCKER_VERIFY_IMAGE": "", "TEAMUP_MCP_VERIFY_IMAGE": "legacy/image:2"},
            clear=False,
        ):
            self.assertEqual(setup._configured_verify_image(), "legacy/image:2")

    def test_default_tailscale_probe_funnel_and_backend_state_strictness(self) -> None:
        status_json = json.dumps(
            {
                "BackendState": "Running",
                "Self": {"DNSName": "parsed-host.tail12345.ts.net."},
            }
        )
        good_funnel = "https://parsed-host.tail12345.ts.net (Funnel on)\n|-- / proxy http://127.0.0.1:8767\n"
        tailnet_only = "https://parsed-host.tail12345.ts.net (tailnet only)\n|-- / proxy http://127.0.0.1:8767\n"

        for needs_auth in ("NeedsMachineAuth", "NeedsLogin"):
            needs_json = json.dumps(
                {"BackendState": needs_auth, "Self": {"DNSName": "parsed-host.tail12345.ts.net."}}
            )
            with mock.patch.object(setup, "_find_executable", return_value="tailscale"), mock.patch.object(
                setup,
                "_run_command",
                return_value=subprocess.CompletedProcess(["tailscale"], 0, needs_json, ""),
            ):
                probed = setup._default_probe_tailscale(8767)
            self.assertIs(probed["loggedIn"], False)
            self.assertIs(probed["funnelActive"], False)

        def make_fake(stdout_text: str, stderr_text: str, rc: int):
            def fake_run(command: list[str], timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
                if command[1:] == ["status", "--json"]:
                    return subprocess.CompletedProcess(command, 0, status_json, "")
                return subprocess.CompletedProcess(command, rc, stdout_text, stderr_text)
            return fake_run

        for stdout_text, stderr_text, rc, expected in (
            (tailnet_only, "", 0, False),
            ("", good_funnel, 0, False),
            (good_funnel, "", 1, False),
            (good_funnel, tailnet_only, 0, True),
        ):
            with mock.patch.object(setup, "_find_executable", return_value="tailscale"), mock.patch.object(
                setup, "_run_command", side_effect=make_fake(stdout_text, stderr_text, rc)
            ):
                probed = setup._default_probe_tailscale(8767)
            self.assertIs(probed["funnelActive"], expected, (stdout_text, stderr_text, rc))

    def test_main_writes_utf8_bytes_without_cp1252_codec_crash(self) -> None:
        class _FakeStdout:
            def __init__(self) -> None:
                self.buffer = io.BytesIO()

            def write(self, s: str) -> int:
                raise UnicodeEncodeError("cp1252", s, 0, 1, "character maps to <undefined>")

            def flush(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as tmp, _no_verify_image_env():
            data_dir = Path(tmp)
            _write_auth_store(data_dir)
            fake_stdout = _FakeStdout()
            with (
                mock.patch.object(setup, "_default_probe_tailscale", _green_tailscale),
                mock.patch.object(setup, "_default_probe_docker", _green_docker),
                mock.patch.object(setup, "_default_probe_gateway", _green_gateway),
                mock.patch.object(setup.sys, "stdout", fake_stdout),
            ):
                rc_human = setup.main(["--lang", "zh", "--data-dir", str(data_dir)])
                rc_json = setup.main(["--json", "--data-dir", str(data_dir)])
            self.assertEqual(rc_human, 0)
            self.assertEqual(rc_json, 0)
            raw = fake_stdout.buffer.getvalue()
            decoded = raw.decode("utf-8")
            self.assertIn("配置向导", decoded)
            self.assertIn("remote-mcp-auth.json", json.dumps(setup.AUTH_STORE_FILENAME))


if __name__ == "__main__":
    unittest.main()
