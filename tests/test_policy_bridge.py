from __future__ import annotations

import unittest

from trisession import policy_bridge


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
            ),
            _focus_impl=fake_focus,
        )
        self.assertFalse(res_untrusted_reg["ok"])
        self.assertEqual(res_untrusted_reg["reason"], "untrusted_registration_file")

        # Exact match succeeds.
        ok = policy_bridge.focus_high_il_window(
            registered_window=reg,
            verify_identity=lambda p, r: policy_bridge._verify_high_il_process(
                p,
                r,
                _probe_process=lambda _pid, _hwnd: _matching_probe(reg),
                _path_trusted=lambda _path: True,
            ),
            _focus_impl=fake_focus,
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["hwnd"], reg["hwnd"])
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


if __name__ == "__main__":
    unittest.main()
