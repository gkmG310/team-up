from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from trisession import cli_contract


def output(text="", *, status="exited", code=0):
    return SimpleNamespace(status=status, exit_code=code, stdout=text.encode(), stderr=b"")


class CliContractTests(unittest.TestCase):
    def test_missing_exact_flag_and_timeout_reject(self):
        role = "kimicode"
        cli = Path("kimi.exe")
        flags = " ".join(cli_contract._FLAGS[role]).replace("--prompt", "--prompt-template")
        with patch.object(cli_contract, "run_headless_process", side_effect=[output("2.8.1"), output(flags)]):
            with self.assertRaisesRegex(ValueError, "^cli_incompatible_flags$"):
                cli_contract.observe_cli_contract(role, cli)
        with patch.object(cli_contract, "run_headless_process", return_value=output(status="timeout")):
            with self.assertRaisesRegex(ValueError, "^cli_incompatible_flags$"):
                cli_contract.observe_cli_contract(role, cli)

    def test_compatible_cli_has_bounded_probe_without_credentials(self):
        role = "antigravity"
        cli = Path("agy.exe")
        flags = " ".join(cli_contract._FLAGS[role])
        with patch.dict("os.environ", {"KIMI_API_KEY": "sensitive", "NODE_OPTIONS": "--require injected"}), (
            patch.object(cli_contract, "run_headless_process", side_effect=[output("Antigravity CLI 1.5.24"), output(flags)])
        ) as run:
            self.assertEqual(cli_contract.observe_cli_contract(role, cli), "1.5.24")
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["--version", "--help"])
        for call in run.call_args_list:
            self.assertNotIn("KIMI_API_KEY", call.kwargs["env"])
            self.assertNotIn("NODE_OPTIONS", call.kwargs["env"])
            self.assertEqual(Path(call.kwargs["env"]["USERPROFILE"]), call.args[1])
            self.assertLessEqual(call.kwargs["timeout"], 6)

    def test_zcode_hidden_option_requires_strict_unknown_argument_control(self):
        role = "zcode"
        cli = Path("ZCode.exe")
        help_text = " ".join(flag for flag in cli_contract._FLAGS[role] if flag != "--output-format")
        common = [output("0.18.3"), output(help_text)]
        self.assertNotIn("--output-format", help_text)
        with patch.object(cli_contract, "run_headless_process", side_effect=common + [output(help_text)]):
            with self.assertRaisesRegex(ValueError, "^cli_incompatible_flags$"):
                cli_contract.observe_cli_contract(role, cli)
        with patch.object(cli_contract, "run_headless_process",
                          side_effect=common + [output(code=1), output(help_text)]) as run:
            self.assertEqual(cli_contract.observe_cli_contract(role, cli), "0.18.3")
            self.assertEqual(run.call_args.args[0][-3:], ["--output-format", "stream-json", "--help"])

    def test_unchanged_pins_do_not_spawn_help_and_success_is_cached_for_exact_bytes(self):
        cli_contract._cache.clear()
        self.addCleanup(cli_contract._cache.clear)
        item = {"trust_mode": "pinned_sha256", "version": "2.8.1", "path": Path("kimi.exe"), "pin_digest": "a"}
        with patch.object(cli_contract, "observe_cli_contract", return_value="2.9.0") as probe:
            self.assertEqual(cli_contract.verified_cli_version("kimicode", item), "2.8.1")
            item["trust_mode"] = "authenticode_publisher"
            self.assertEqual(cli_contract.verified_cli_version("kimicode", item), "2.9.0")
            self.assertEqual(cli_contract.verified_cli_version("kimicode", item), "2.9.0")
            probe.assert_called_once_with("kimicode", item["path"])
            item["pin_digest"] = "b"
            self.assertEqual(cli_contract.verified_cli_version("kimicode", item), "2.9.0")
            self.assertEqual(probe.call_count, 2)
