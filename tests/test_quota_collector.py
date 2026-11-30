from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from trisession.quota_collector import (
    ROLES,
    build_default_probes,
    collect_quotas,
    write_quotas_atomic,
)
from trisession.quota_telemetry import MAX_SUMMARY_BYTES, project_quota


class QuotaCollectorTests(unittest.TestCase):
    def test_roles_and_default_probes_never_fabricate_when_absent(self) -> None:
        self.assertEqual(
            ROLES,
            ("codex", "antigravity", "opencode", "kimicode", "kimiwork", "dsh"),
        )
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw) / "empty-home"
            home.mkdir()
            probes = build_default_probes(home=home)
            summary = collect_quotas(probes=probes, today=date(2026, 11, 30))
            self.assertEqual(summary["_format"], "teamup-quotas-v2")
            self.assertEqual(summary["entries"], {})
            self.assertEqual(project_quota(summary, today=date(2026, 11, 30)), {})

    def test_default_probes_read_real_local_files_and_ignore_corrupt_json(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw) / "home"
            (home / ".codex").mkdir(parents=True)
            (home / ".dsh").mkdir(parents=True)
            (home / ".codex" / "quota.json").write_text(
                json.dumps(
                    {
                        "ratio": 0.72,
                        "context_ratio": 0.31,
                        "five_hour_ratio": 0.8,
                        "weekly_ratio": 0.6,
                        "cache_hit_ratio": 0.9,
                        "source": "native",
                        "token": "secret-should-not-copy",
                    }
                ),
                encoding="utf-8",
            )
            (home / ".dsh" / "quota.json").write_text("{bad json", encoding="utf-8")

            probes = build_default_probes(home=home)
            summary = collect_quotas(probes=probes, today=date(2026, 11, 30))
            self.assertIn("codex", summary["entries"])
            self.assertNotIn("dsh", summary["entries"])
            self.assertNotIn("token", summary["entries"]["codex"])

            projected = project_quota(summary, today=date(2026, 11, 30))
            self.assertEqual(
                projected,
                {
                    "codex": {
                        "source": "native",
                        "remainingRatio": 0.72,
                        "contextRatio": 0.31,
                        "cacheHitRatio": 0.9,
                        "fiveHourRatio": 0.8,
                        "weeklyRatio": 0.6,
                    }
                },
            )

    def test_timeout_and_exception_isolation_do_not_block_batch(self) -> None:
        def slow_probe():
            time.sleep(2.5)
            return {"ratio": 0.5}

        def broken_probe():
            raise RuntimeError("boom")

        def corrupt_json_probe():
            return json.loads("{not valid json")

        def healthy_dsh():
            return {"ratio": 0.85, "context_ratio": 0.2}

        def healthy_kimi():
            return {"ratio": 0.6, "source": "manual"}

        start = time.monotonic()
        summary = collect_quotas(
            probes={
                "codex": slow_probe,
                "antigravity": broken_probe,
                "opencode": corrupt_json_probe,
                "dsh": healthy_dsh,
                "kimicode": healthy_kimi,
                "kimiwork": lambda: {},
            },
            timeout_sec=0.15,
            today=date(2026, 11, 30),
        )
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 0.8)
        self.assertEqual(set(summary["entries"].keys()), {"dsh", "kimicode"})

        projected = project_quota(summary, today=date(2026, 11, 30))
        self.assertEqual(
            projected,
            {
                "dsh": {"source": "native", "remainingRatio": 0.85, "contextRatio": 0.2},
                "kimicode": {"source": "manual", "remainingRatio": 0.6},
            },
        )

    def test_drops_invalid_nan_inf_bool_and_out_of_range_ratios(self) -> None:
        summary = collect_quotas(
            probes={
                "codex": lambda: {"ratio": float("nan")},
                "antigravity": lambda: {"ratio": float("inf")},
                "opencode": lambda: {"ratio": -0.01},
                "kimicode": lambda: {"ratio": 1.01},
                "kimiwork": lambda: {"ratio": True, "context_ratio": "0.5"},
                "dsh": lambda: {
                    "ratio": float("nan"),
                    "context_ratio": 0.42,
                    "five_hour_ratio": 1.5,
                    "weekly_ratio": 0.0,
                    "cache_hit_ratio": 1.0,
                },
            },
            today=date(2026, 11, 30),
        )
        self.assertEqual(set(summary["entries"].keys()), {"dsh"})
        self.assertEqual(
            project_quota(summary, today=date(2026, 11, 30)),
            {
                "dsh": {
                    "source": "native",
                    "contextRatio": 0.42,
                    "cacheHitRatio": 1.0,
                    "weeklyRatio": 0.0,
                }
            },
        )

    def test_write_quotas_atomic_enforces_size_and_cleans_up_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            target = root / "quotas.json"
            summary = collect_quotas(
                probes={"codex": lambda: {"ratio": 0.9}},
                today=date(2026, 11, 30),
            )
            written = write_quotas_atomic(target, summary)
            self.assertEqual(written, target)
            self.assertTrue(target.is_file())
            self.assertLessEqual(len(target.read_bytes()), MAX_SUMMARY_BYTES)
            loaded = json.loads(target.read_text(encoding="utf-8"))
            self.assertIn("codex", project_quota(loaded, today=date(2026, 11, 30)))

            # Failure during os.replace cleans up temp file and preserves existing target.
            before_bytes = target.read_bytes()
            with patch("trisession.quota_collector.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    write_quotas_atomic(target, summary)
            self.assertEqual(target.read_bytes(), before_bytes)
            leftovers = [p for p in root.iterdir() if p.name != "quotas.json"]
            self.assertEqual(leftovers, [])

            # Oversized summary is rejected before touching target.
            oversized = {
                "_format": "teamup-quotas-v2",
                "generated_at": "2026-11-30T00:00:00+00:00",
                "entries": {"codex": {"ratio": 0.5, "padding": "x" * (MAX_SUMMARY_BYTES + 200)}},
            }
            with self.assertRaises(ValueError):
                write_quotas_atomic(target, oversized)
            self.assertEqual(target.read_bytes(), before_bytes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
