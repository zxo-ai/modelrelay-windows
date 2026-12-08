import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import domain
from models import Endpoint, Quota, percent_text
from router import Router


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = Path(self.temp.name) / "profile" / "settings.json"
        self.now = datetime(2030, 3, 5, 12, tzinfo=UTC)
        self.entries = [
            Endpoint("a", "CLI A", "Vendor", "CLI", strengths=("编程",), available=True, can_execute=True),
            Endpoint("b", "Desktop B", "Vendor", "桌面", strengths=("写作",), available=True),
            Endpoint("c", "Offline C", "Vendor", "CLI", strengths=("编程",), available=False, can_execute=True),
        ]
        self.readings = {}
        self.router = self.new_router()

    def new_router(self):
        router = Router(self.settings, lambda: self.now, lambda: self.entries, lambda entries: self.readings.copy())
        router.refresh()
        return router

    def reading(self, pct, *, lifetime=3, reset=10):
        return Quota(pct, "供应商", "余额", self.now, self.now + timedelta(minutes=reset),
                     self.now + timedelta(minutes=lifetime))

    def test_explicit_domain_and_quota_change_the_recommendation(self):
        self.assertEqual(self.router.rank("编程", "写一篇文章")[0].endpoint.id, "a")
        self.router.set_manual("a", 1, 3)
        self.router.set_manual("b", 91, 3)
        self.assertEqual(self.router.rank("写作", "")[0].endpoint.id, "b")
        ranked = self.router.rank("自动", "rewrite the email")
        self.assertEqual(ranked[0].endpoint.id, "b")
        self.assertFalse(ranked[-1].eligible)

    def test_current_zero_blocks_only_its_own_surface(self):
        self.readings["a"] = self.reading(0)
        self.router.refresh()
        self.router.set_manual("a", 100, 40)
        ranked = self.router.rank("编程", "")
        self.assertEqual(ranked[0].endpoint.id, "b")
        self.assertFalse(next(c for c in ranked if c.endpoint.id == "a").eligible)
        self.assertIsNone(self.router.get_quota("b").remaining_percent)

    def test_known_exhaustion_overrides_an_unknown_window(self):
        self.router.set_manual("a", 0, 1)
        self.assertFalse(next(c for c in self.router.rank("编程", "") if c.endpoint.id == "a").eligible)
        self.now += timedelta(hours=1)
        refreshed = next(c for c in self.router.rank("编程", "") if c.endpoint.id == "a")
        self.assertTrue(refreshed.eligible)
        self.assertIsNone(refreshed.quota.remaining_percent)

    def test_reset_and_stale_snapshot_never_regenerate_a_balance(self):
        for lifetime, reset in ((2, 1), (1, 2)):
            self.readings["a"] = self.reading(32.5, lifetime=lifetime, reset=reset)
            self.router.refresh()
            self.assertEqual(self.router.get_quota("a").remaining_percent, 32.5)
            self.now += timedelta(minutes=1)
            self.assertIsNone(self.router.get_quota("a").remaining_percent)

    def test_failed_probe_cannot_reopen_a_recently_exhausted_entry(self):
        self.readings["a"] = self.reading(0, lifetime=4, reset=2)
        self.router.refresh()
        self.readings["a"] = Quota(source="供应商", detail="查询超时")
        self.router.refresh()
        self.assertEqual(self.router.get_quota("a").remaining_percent, 0)
        self.assertIn("上次", self.router.get_quota("a").detail)
        self.now += timedelta(minutes=2)
        self.router.refresh()
        self.assertIsNone(self.router.get_quota("a").remaining_percent)

    def test_clock_correction_keeps_future_official_and_manual_values_out_of_routing(self):
        self.readings["a"] = self.reading(70)
        self.router.refresh()
        self.router.set_manual("b", 30, 24)
        sampled = self.now
        self.now -= timedelta(seconds=20)
        self.assertEqual(self.router.get_quota("a").remaining_percent, 70)
        self.now -= timedelta(days=1)
        for entry in ("a", "b"):
            q = self.router.get_quota(entry)
            self.assertIsNone(q.remaining_percent)
            self.assertEqual(q.observed_utc, sampled)
        self.router.set_manual("a", 45, 1)
        self.assertEqual(self.router.get_quota("a").remaining_percent, 45)

    def test_new_official_reading_reopens_entry_immediately(self):
        self.readings["a"] = self.reading(0)
        self.router.refresh()
        self.readings["a"] = self.reading(86)
        self.router.refresh()
        self.assertEqual(self.router.get_quota("a").remaining_percent, 86)

    def test_preference_round_trip_and_restore(self):
        self.router.set_manual("a", 22.5, 4)
        self.router.set_strengths("b", ["研究"])
        restored = self.new_router()
        self.assertEqual(restored.get_strengths("b"), ("研究",))
        self.assertEqual(restored.get_quota("a").remaining_percent, 22.5)
        restored.set_strengths("b", None)
        restored.clear_manual("a")
        self.assertEqual(self.new_router().get_strengths("b"), ("写作",))
        self.assertFalse(self.new_router().has_manual("a"))

    def test_failed_persistence_keeps_previous_values(self):
        self.router.set_manual("a", 40, 3)
        with patch("router.os.replace", side_effect=OSError("test disk error")):
            with self.assertRaises(OSError):
                self.router.set_manual("a", 90, 1)
        self.assertEqual(self.router.get_quota("a").remaining_percent, 40)
        self.assertEqual(self.new_router().get_quota("a").remaining_percent, 40)

    def test_language_survives_restart_without_changing_legacy_preferences(self):
        self.assertEqual(self.router.language, "en")
        self.router.set_manual("a", 45, 4)
        self.router.set_strengths("b", ["研究"])
        legacy = json.loads(self.settings.read_text("utf-8"))
        del legacy["language"]
        self.settings.write_text(json.dumps(legacy), encoding="utf-8")
        upgraded = self.new_router()
        self.assertEqual(upgraded.language, "en")
        upgraded.set_language("zh")
        restored = self.new_router()
        self.assertEqual(restored.language, "zh")
        self.assertEqual(restored.get_quota("a").remaining_percent, 45)
        self.assertEqual(restored.get_strengths("b"), ("研究",))
        restored.set_manual("b", 34, 1)
        self.assertEqual(self.new_router().language, "zh")
        with patch("router.os.replace", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                restored.set_language("en")
        self.assertEqual(restored.language, "zh")
        restored.set_language("en")
        self.assertEqual(self.new_router().language, "en")

    def test_failure_changes_ranking_temporarily(self):
        self.router.report_failure("a")
        self.assertEqual(self.router.rank("编程", "")[0].endpoint.id, "b")
        self.now += timedelta(minutes=5)
        self.assertEqual(self.router.rank("编程", "")[0].endpoint.id, "a")

    def test_invalid_manual_data_does_not_mask_valid_records(self):
        self.router.set_manual("a", 40, 2)
        data = json.loads(self.settings.read_text("utf-8"))
        data["manual"]["b"] = {"remaining": 130, "observed": "", "expires": ""}
        self.settings.write_text(json.dumps(data), encoding="utf-8")
        restored = self.new_router()
        self.assertFalse(restored.has_manual("b"))
        self.assertEqual(restored.get_quota("a").remaining_percent, 40)

    def test_validation_and_rounding(self):
        for value in (-1, math.nan, math.inf, 105):
            with self.assertRaises(ValueError):
                self.router.set_manual("a", value, 2)
        for value, rendered in ((None, "未知"), (0, "0%"), (.001, "<0.1%"), (99.999, ">99.9%"), (100, "100%")):
            self.assertEqual(percent_text(value), rendered)
        self.assertEqual(domain.detect("核对全文上下两章"), "长文档")
        self.assertEqual(domain.detect("请调试我的函数"), "编程")
        self.assertEqual(domain.detect("请证明方程的结论"), "推理")
        self.assertEqual(domain.detect("Compute 17 + 19."), "推理")
        self.assertEqual(domain.detect("a " * 60000 + " 请证明这个公式。"), "推理")


if __name__ == "__main__":
    unittest.main()
