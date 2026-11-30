from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from trisession.kimi_contract import to_kimi_2_2
from trisession.quota_telemetry import MAX_SUMMARY_BYTES, project_quota, read_protected_quota
from trisession.snapshot import _add_production_status


class QuotaTelemetryTests(unittest.TestCase):
    def test_public_ratios_never_contain_provider_or_account_metadata(self):
        base = {"as_of_date": "2026-11-30", "expires_at": "2026-12-01"}
        input_data = {"_format": "teamup-quotas-v2", "entries": {
            "kimicode": {**base, "source": "native", "ratio": 0,
                         "context_ratio": .43751, "cache_hit_ratio": .8,
                         "five_hour_ratio": .9, "weekly_ratio": .1,
                         "model": "private-model", "account": "private-account"},
            "opencode": {**base, "source": "cc-switch-cost-estimate", "ratio": .65,
                         "cache_hit_ratio": .8},
            "dsh": {**base, "source": "manual", "ratio": True},
            "codex": {**base, "source": "native", "context_ratio": float("inf")},
            "antigravity": {**base, "source": "private-provenance", "ratio": .9},
            "extra": {**base, "source": "native", "ratio": .9},
        }}
        output = project_quota(input_data, today=date(2026, 11, 30))
        self.assertEqual(output, {
            "kimicode": {"source": "native", "remainingRatio": 0, "contextRatio": .4375,
                         "cacheHitRatio": .8, "fiveHourRatio": .9, "weeklyRatio": .1},
            "opencode": {"source": "estimate", "remainingRatio": .65},
        })

    def test_absent_stale_future_and_legacy_entries_do_not_fill_meters(self):
        base = {"source": "manual", "ratio": .5, "as_of_date": "2026-11-29", "expires_at": "2026-11-30"}
        entries = {"dsh": {**base, "stale": True},
                   "codex": {**base, "expires_at": "2026-11-29"},
                   "kimiwork": {**base, "as_of_date": "2026-12-01"},
                   "opencode": {**base, "ratio": 100},
                   "antigravity": {**base, "expires_at": ""},
                   "kimicode": .5}
        self.assertEqual(project_quota({"_format": "teamup-quotas-v2", "entries": entries},
                                      today=date(2026, 11, 30)), {})
        self.assertEqual(project_quota({"opencode": .5}), {})

    def test_protected_summary_is_read_only_bounded_and_transmitted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "quotas.json"
            sid = "S-1-5-21-100-100-100-500"
            deployment = {"protected_config_root": str(root), "service_sid": sid}
            today = datetime.now(timezone.utc).date()
            summary = {"_format": "teamup-quotas-v2", "entries": {
                "codex": {"ratio": .5, "source": "manual", "as_of_date": str(today),
                          "expires_at": str(today + timedelta(days=1))}}}
            path.write_text(json.dumps(summary), encoding="utf-8")
            with patch("trisession.quota_telemetry.verify_protected_path", return_value=False):
                self.assertEqual(read_protected_quota(deployment), {})
            with patch("trisession.quota_telemetry.verify_protected_path", return_value=True) as verify:
                before = path.read_bytes()
                quota = read_protected_quota(deployment)
                verify.assert_called_once_with(path, service_sid=sid, private=True, exact_trust=True)
                self.assertEqual(path.read_bytes(), before)
                public = {}
                _add_production_status(public, {}, None, False, quota)
                self.assertEqual(to_kimi_2_2(public)["stardust"]["quota"],
                                 {"codex": {"source": "manual", "remainingRatio": .5}})
                path.write_bytes(b" " * MAX_SUMMARY_BYTES + before)
                self.assertEqual(read_protected_quota(deployment), {})
