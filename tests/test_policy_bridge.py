from __future__ import annotations

import unittest

from trisession import policy_bridge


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

    def test_focus_rejects_title_only_and_untrusted_identities(self) -> None:
        called = {"focus": 0}

        def fake_focus(pid: int, title: str, hwnd: int | None) -> dict:
            called["focus"] += 1
            return {"ok": True, "pid": pid, "title": title, "hwnd": hwnd or 1}

        for kwargs in (
            {"pid": None},
            {"pid": 0},
            {"pid": -5},
            {"pid": True},
            {"registered_window": {"title": policy_bridge.WINDOW_TITLE}},
            {"pid": 100, "registered_window": {"pid": 200, "title": policy_bridge.WINDOW_TITLE}},
            {"pid": 100, "registered_window": {"pid": 100, "title": "Spoofed"}},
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

    def test_focus_rejects_medium_il_or_failed_verifier_even_with_pid(self) -> None:
        called = {"focus": 0}

        def fake_focus(pid: int, title: str, hwnd: int | None) -> dict:
            called["focus"] += 1
            return {"ok": True}

        res = policy_bridge.focus_high_il_window(
            pid=4321,
            registered_window={"pid": 4321, "title": policy_bridge.WINDOW_TITLE},
            verify_identity=lambda p, reg: (False, "low_or_medium_integrity_rejected"),
            _focus_impl=fake_focus,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "low_or_medium_integrity_rejected")
        self.assertEqual(called["focus"], 0)

        def raising_verifier(pid: int, reg: dict | None) -> tuple[bool, str]:
            raise RuntimeError("access denied")

        res2 = policy_bridge.focus_high_il_window(
            pid=4321,
            verify_identity=raising_verifier,
            _focus_impl=fake_focus,
        )
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["reason"], "identity_unverified")
        self.assertEqual(called["focus"], 0)

    def test_focus_verified_high_il_window_and_degrade_paths(self) -> None:
        ok = policy_bridge.focus_high_il_window(
            pid=9001,
            registered_window={"pid": 9001, "hwnd": 77, "title": policy_bridge.WINDOW_TITLE},
            verify_identity=lambda p, reg: (p == 9001, "ok"),
            _focus_impl=lambda p, t, h: {"ok": True, "pid": p, "title": t, "hwnd": h},
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["hwnd"], 77)

        denied = policy_bridge.focus_high_il_window(
            pid=9001,
            verify_identity=lambda p, reg: (True, "ok"),
            _focus_impl=lambda p, t, h: {"ok": False, "reason": "foreground_denied"},
        )
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["reason"], "foreground_denied")
        self.assertIn("人工确认", denied["hint"])

        def crash(pid: int, title: str, hwnd: int | None) -> dict:
            raise OSError("win32 failure")

        crashed = policy_bridge.focus_high_il_window(
            pid=9001,
            verify_identity=lambda p, reg: (True, "ok"),
            _focus_impl=crash,
        )
        self.assertFalse(crashed["ok"])
        self.assertEqual(crashed["reason"], "focus_failed")


if __name__ == "__main__":
    unittest.main()
