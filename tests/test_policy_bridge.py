from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from trisession import admin_auth, policy_bridge


def _protected_reg(**overrides) -> dict:
    base = {
        "protected": True,
        "pid": 9001,
        "hwnd": 77,
        "title": policy_bridge.WINDOW_TITLE,
        "creation_time": 133700000000000000,
        "executable_path": r"C:\ProgramData\TeamUpR9SixProd-new\approval-package\runtime\python.exe",
        "registration_path": r"C:\ProgramData\TeamUpR9SixProd-new\public\approval-window.json",
    }
    base.update(overrides)
    return base


def _matching_probe(reg: dict, **overrides) -> dict:
    base = {
        "alive": True,
        "creation_time": reg["creation_time"],
        "executable_path": reg["executable_path"],
        "integrity_rid": 0x3000,
        "window_pid": reg["pid"],
        "window_visible": True,
        "window_title": reg["title"],
    }
    base.update(overrides)
    return base


class PolicyBridgeTest(unittest.TestCase):
    @unittest.skipUnless(admin_auth.os.name == "nt", "Windows ACL contract")
    def test_public_registration_allows_read_only_aces_only_for_descriptor(self) -> None:
        from scripts import approval_window

        with tempfile.TemporaryDirectory() as tmp:
            # Run path policy against the actual directory/file identities. Simulate
            # their DACLs because this test does not elevate to change file owners.
            public = Path(tmp).resolve() / "public"
            public.mkdir()
            reg_path = public / "approval-window.json"
            exe = public.parent / "python.exe"
            exe.touch()
            reg = _protected_reg(registration_path=str(reg_path), executable_path=str(exe))
            security = {public: 0x001200A9, reg_path: 0x001200A9}  # ReadAndExecute, Synchronize
            public_files = {public, reg_path}

            def access_is_protected(path, anchors, denied_rights, *, exact_trust=False, **_):
                self.assertIn(admin_auth.BUILTIN_ADMINS_SID, anchors)
                rights = security.get(path, 0)
                if path.parent == public and path != reg_path:
                    public_files.add(path)
                    rights = 0x001200A9  # Temporary file inherits public readers.
                return not (rights and exact_trust or rights & denied_rights)

            def probe(pid, hwnd):
                return _matching_probe(reg)

            def check():
                return policy_bridge._verify_high_il_process(reg["pid"], reg, _probe_process=probe)

            with (
                patch.object(admin_auth, "_path_access_is_protected", side_effect=access_is_protected),
                patch.object(approval_window, "_set_registration_owner") as set_owner,
            ):
                self.assertFalse(admin_auth.verify_protected_path(public, exact_trust=True))
                approval_window.write_window_registration(reg, reg_path, require_protected=True)
                set_owner.assert_called_once()
                self.assertIn(set_owner.call_args.args[0], public_files)
                self.assertEqual(check(), (True, "ok"))

                security[reg_path] |= 0x02  # FILE_WRITE_DATA
                self.assertEqual(check(), (False, "untrusted_registration_file"))
                security[reg_path] = 0x001200A9
                security[public] |= 0x02  # FILE_ADD_FILE
                self.assertEqual(check(), (False, "untrusted_registration_file"))
                with self.assertRaisesRegex(PermissionError, "unprotected registration directory"):
                    approval_window.write_window_registration(reg, reg_path, require_protected=True)
                security[public] = 0x001200A9

                # The protected executable cannot gain this registration exception.
                security[exe] = 0x001200A9
                self.assertEqual(check(), (False, "untrusted_process_image"))

    def test_policy_normalization_and_legacy_default(self) -> None:
        self.assertEqual(policy_bridge.normalize_policy("strict"), "strict")
        self.assertEqual(policy_bridge.normalize_policy("AUTO"), "auto")
        self.assertEqual(policy_bridge.normalize_policy("default"), "auto")
        self.assertEqual(policy_bridge.normalize_policy("turbo"), "turbo")
        self.assertEqual(policy_bridge.policy_label("default"), "常规自动 · 关键确认")

        for bad in ("", "allow_all", None, 123):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    policy_bridge.normalize_policy(bad)

    def test_queue_policy_change_never_applies_directly(self) -> None:
        pending = policy_bridge.queue_policy_change("turbo", requested_by="user", reason="batch build")
        self.assertEqual(pending["status"], "pending_approval")
        self.assertFalse(pending["applied"])
        self.assertTrue(pending["requires_high_il"])
        self.assertEqual(pending["target_policy"], "turbo")
        self.assertEqual(pending["target_label"], "尽量自动")

        with self.assertRaises(ValueError):
            policy_bridge.queue_policy_change("unknown")

    def test_focus_rejects_bare_pid_title_only_and_unprotected_registrations(self) -> None:
        called = {"focus": 0}

        def fake_focus(pid: int, title: str, hwnd: int) -> dict:
            called["focus"] += 1
            return {"ok": True, "pid": pid, "title": title, "hwnd": hwnd}

        reg_missing_path = _protected_reg()
        del reg_missing_path["registration_path"]

        for kwargs in (
            {"pid": None},
            {"pid": 9001},
            {"pid": 0},
            {"pid": True},
            {"registered_window": {"title": policy_bridge.WINDOW_TITLE, "pid": 9001}},
            {"registered_window": _protected_reg(protected=False)},
            {"registered_window": _protected_reg(hwnd=0)},
            {"registered_window": _protected_reg(creation_time=0)},
            {"registered_window": _protected_reg(executable_path="")},
            {"registered_window": reg_missing_path},
            {"registered_window": _protected_reg(registration_path="")},
            {"registered_window": _protected_reg(registration_path="   ")},
            {"pid": 100, "registered_window": _protected_reg(pid=200)},
            {"registered_window": _protected_reg(title="Spoofed")},
        ):
            res = policy_bridge.focus_high_il_window(
                **kwargs,
                verify_identity=lambda p, reg: (True, "ok"),
                _focus_impl=fake_focus,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "untrusted_window_identity")
            self.assertIn("人工确认", res["hint"])

        self.assertEqual(called["focus"], 0)

    def test_real_verifier_binds_live_process_image_creation_time_il_and_hwnd(self) -> None:
        reg = _protected_reg()
        called = {"focus": 0}

        def fake_focus(pid: int, title: str, hwnd: int) -> dict:
            called["focus"] += 1
            return {"ok": True, "pid": pid, "title": title, "hwnd": hwnd}

        counterexamples = [
            ("low_or_medium_integrity_rejected", _matching_probe(reg, integrity_rid=0x2000), True),
            ("process_identity_mismatch", _matching_probe(reg, creation_time=999), True),
            ("process_not_alive", _matching_probe(reg, alive=False), True),
            ("untrusted_process_image", _matching_probe(reg, executable_path=r"C:\Windows\System32\cmd.exe"), True),
            ("untrusted_process_image", _matching_probe(reg), False),
            ("window_ownership_mismatch", _matching_probe(reg, window_pid=1234), True),
            ("window_ownership_mismatch", _matching_probe(reg, window_title="Fake Dialog"), True),
            ("window_ownership_mismatch", _matching_probe(reg, window_visible=False), True),
        ]

        for expected_reason, probe_data, exe_trusted in counterexamples:
            with self.subTest(expected_reason=expected_reason, exe_trusted=exe_trusted):
                res = policy_bridge.focus_high_il_window(
                    registered_window=reg,
                    verify_identity=lambda p, r, pd=probe_data, tr=exe_trusted: policy_bridge._verify_high_il_process(
                        p,
                        r,
                        _probe_process=lambda _pid, _hwnd, d=pd: d,
                        _path_trusted=lambda path, t=tr: ("approval-window.json" in str(path)) or t,
                        _read_registration=lambda _path, r_copy=reg: dict(r_copy),
                    ),
                    _focus_impl=fake_focus,
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["reason"], expected_reason)
                self.assertIn("人工确认", res["hint"])

        self.assertEqual(called["focus"], 0)

        # Unprotected registration file fails closed too.
        res_untrusted_reg = policy_bridge.focus_high_il_window(
            registered_window=reg,
            verify_identity=lambda p, r: policy_bridge._verify_high_il_process(
                p,
                r,
                _probe_process=lambda _pid, _hwnd: _matching_probe(reg),
                _path_trusted=lambda path: "approval-window.json" not in str(path),
                _read_registration=lambda _path: dict(reg),
            ),
            _focus_impl=fake_focus,
        )
        self.assertFalse(res_untrusted_reg["ok"])
        self.assertEqual(res_untrusted_reg["reason"], "untrusted_registration_file")

        # Tampered or mismatched registration file content fails closed.
        for bad_payload in (
            [],
            "not-a-dict",
            {**reg, "pid": 9999},
            {**reg, "hwnd": 8888},
            {**reg, "title": "Spoofed Title"},
            {**reg, "creation_time": 12345},
            {**reg, "executable_path": r"C:\Windows\System32\notepad.exe"},
            {**reg, "protected": False},
        ):
            with self.subTest(bad_payload=bad_payload):
                res_mismatch = policy_bridge.focus_high_il_window(
                    registered_window=reg,
                    verify_identity=lambda p, r, bp=bad_payload: policy_bridge._verify_high_il_process(
                        p,
                        r,
                        _probe_process=lambda _pid, _hwnd: _matching_probe(reg),
                        _path_trusted=lambda _path: True,
                        _read_registration=lambda _path, payload=bp: payload,
                    ),
                    _focus_impl=fake_focus,
                )
                self.assertFalse(res_mismatch["ok"])
                self.assertEqual(res_mismatch["reason"], "registration_binding_mismatch")
                self.assertIn("人工确认", res_mismatch["hint"])

        self.assertEqual(called["focus"], 0)

        # Exact match succeeds.
        ok = policy_bridge.focus_high_il_window(
            registered_window=reg,
            verify_identity=lambda p, r: policy_bridge._verify_high_il_process(
                p,
                r,
                _probe_process=lambda _pid, _hwnd: _matching_probe(reg),
                _path_trusted=lambda _path: True,
                _read_registration=lambda _path: dict(reg),
            ),
            _focus_impl=fake_focus,
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["hwnd"], reg["hwnd"])
        self.assertEqual(called["focus"], 1)

    def test_real_verifier_reads_registration_file_from_disk_and_normalizes_exe(self) -> None:
        called = {"focus": 0}

        def fake_focus(pid: int, title: str, hwnd: int) -> dict:
            called["focus"] += 1
            return {"ok": True, "pid": pid, "title": title, "hwnd": hwnd}

        with tempfile.TemporaryDirectory() as tmp:
            reg_file = Path(tmp) / "approval-window.json"
            reg = _protected_reg(registration_path=str(reg_file))

            # Missing file -> untrusted_registration_file
            res_missing = policy_bridge.focus_high_il_window(
                registered_window=reg,
                verify_identity=lambda p, r: policy_bridge._verify_high_il_process(
                    p,
                    r,
                    _probe_process=lambda _pid, _hwnd: _matching_probe(reg),
                    _path_trusted=lambda _path: True,
                ),
                _focus_impl=fake_focus,
            )
            self.assertFalse(res_missing["ok"])
            self.assertEqual(res_missing["reason"], "untrusted_registration_file")

            # Corrupt JSON -> untrusted_registration_file
            reg_file.write_text("{not valid json", encoding="utf-8")
            res_corrupt = policy_bridge.focus_high_il_window(
                registered_window=reg,
                verify_identity=lambda p, r: policy_bridge._verify_high_il_process(
                    p,
                    r,
                    _probe_process=lambda _pid, _hwnd: _matching_probe(reg),
                    _path_trusted=lambda _path: True,
                ),
                _focus_impl=fake_focus,
            )
            self.assertFalse(res_corrupt["ok"])
            self.assertEqual(res_corrupt["reason"], "untrusted_registration_file")

            # Valid file with case/slash normalized executable_path -> succeeds
            disk_payload = {
                "pid": reg["pid"],
                "hwnd": reg["hwnd"],
                "title": reg["title"],
                "creation_time": reg["creation_time"],
                "executable_path": reg["executable_path"].lower().replace("\\", "/"),
            }
            reg_file.write_text(json.dumps(disk_payload), encoding="utf-8")
            res_ok = policy_bridge.focus_high_il_window(
                registered_window=reg,
                verify_identity=lambda p, r: policy_bridge._verify_high_il_process(
                    p,
                    r,
                    _probe_process=lambda _pid, _hwnd: _matching_probe(reg),
                    _path_trusted=lambda _path: True,
                ),
                _focus_impl=fake_focus,
            )
            self.assertTrue(res_ok["ok"])
            self.assertEqual(called["focus"], 1)

            # Tamper file pid on disk -> registration_binding_mismatch
            disk_payload["pid"] = 123456
            reg_file.write_text(json.dumps(disk_payload), encoding="utf-8")
            res_tampered = policy_bridge.focus_high_il_window(
                registered_window=reg,
                verify_identity=lambda p, r: policy_bridge._verify_high_il_process(
                    p,
                    r,
                    _probe_process=lambda _pid, _hwnd: _matching_probe(reg),
                    _path_trusted=lambda _path: True,
                ),
                _focus_impl=fake_focus,
            )
            self.assertFalse(res_tampered["ok"])
            self.assertEqual(res_tampered["reason"], "registration_binding_mismatch")
            self.assertIn("人工确认", res_tampered["hint"])
            self.assertEqual(called["focus"], 1)

    def test_focus_degrade_paths_on_win32_failure(self) -> None:
        reg = _protected_reg()
        denied = policy_bridge.focus_high_il_window(
            registered_window=reg,
            verify_identity=lambda p, r: (True, "ok"),
            _focus_impl=lambda p, t, h: {"ok": False, "reason": "foreground_denied"},
        )
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["reason"], "foreground_denied")
        self.assertIn("人工确认", denied["hint"])

        def crash(pid: int, title: str, hwnd: int) -> dict:
            raise OSError("win32 failure")

        crashed = policy_bridge.focus_high_il_window(
            registered_window=reg,
            verify_identity=lambda p, r: (True, "ok"),
            _focus_impl=crash,
        )
        self.assertFalse(crashed["ok"])
        self.assertEqual(crashed["reason"], "focus_failed")

    def test_approval_readiness_verifies_running_instance_pid_despite_duplicate_run_result(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pub = root / "public"
            pub.mkdir()
            exe = root / "approval-package" / "runtime" / "python.exe"
            reg_file = pub / "approval-window.json"
            reg = {
                "protected": True,
                "pid": 12268,
                "hwnd": 132144,
                "title": policy_bridge.WINDOW_TITLE,
                "creation_time": 134409901714971547,
                "executable_path": str(exe),
                "registration_path": str(reg_file),
            }
            dup_payload = {
                "state": 4,
                "level": 1,
                "logon": 3,
                "result": -2147020576,  # 0x800710E0 from duplicate Run() while already running
                "started": reg["creation_time"] + 167 * 10_000_000,
                "executable": str(exe),
                "principal": "S-1-5-21-1-2-3-500",
                "current": "S-1-5-21-1-2-3-500",
                "instances": {"pid": 12268, "state": 4},
            }
            wrong_pid_payload = {**dup_payload, "instances": {"pid": 99999, "state": 4}}
            with patch.object(policy_bridge, "_verify_high_il_process", return_value=(False, "identity_unverified")), \
                 patch.object(policy_bridge, "verify_protected_path", return_value=True), \
                 patch.object(policy_bridge.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps(dup_payload))):
                self.assertEqual(policy_bridge.approval_readiness(reg, pub), "verified_scheduled_task")
            with patch.object(policy_bridge, "_verify_high_il_process", return_value=(False, "identity_unverified")), \
                 patch.object(policy_bridge, "verify_protected_path", return_value=True), \
                 patch.object(policy_bridge.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps(wrong_pid_payload))):
                self.assertEqual(policy_bridge.approval_readiness(reg, pub), "unverified")
        ctl = (Path(__file__).resolve().parents[1] / "scripts" / "TeamUpServiceControl.ps1").read_text(encoding="utf-8")
        self.assertIn("if ($approval.State -notin @(2, 4))", ctl)


if __name__ == "__main__":
    unittest.main()
