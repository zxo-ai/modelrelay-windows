"""Provider format and routing regressions. All reports are synthetic."""
import pathlib
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from models import Endpoint
from quota_reader import QuotaUnavailable, parse_quota, read
from quota_text import translate


NOW = datetime(2030, 1, 1, 12, tzinfo=UTC)
NEXT = NOW + timedelta(days=2)


def codex(**bucket):
    return parse_quota("codex-cli", {"rateLimits": {"limitId": "codex", **bucket}}, NOW)


def used(percent, minutes=300, reset=None):
    return {"usedPercent": percent, "windowDurationMins": minutes,
            "resetsAt": int(reset.timestamp()) if reset else None}


def agy_group(name, fraction, reset=NEXT, models=""):
    return {"name": name, "description": "Models within this group: " + models,
            "buckets": [{"window": "weekly", "remaining_fraction": fraction, "reset_time": reset.isoformat()}]}


def agy(*groups):
    return {"status": "SUCCESS", "command": {"data": {"groups": list(groups)}}}


def claude(text, model=None):
    return parse_quota("claude-cli", {"is_error": False, "num_turns": 0, "result": text,
                                     "_modelrelay_selected_model": model}, NOW)


class QuotaTests(unittest.TestCase):
    def test_codex_uses_reported_duration_and_bottleneck(self):
        q = codex(primary=used(60, 10080, NEXT), secondary=used(15, 300))
        self.assertEqual(q.remaining_percent, 40)
        self.assertEqual(q.reset_utc, NEXT)
        self.assertEqual(q.expires_utc, NOW + timedelta(minutes=5))
        self.assertIn("7 天", q.detail)
        self.assertIn("5 小时", q.detail)

    def test_codex_rejects_missing_invalid_and_expired_windows(self):
        for value in (None, True, -1, 101, "NaN", float("inf")):
            with self.subTest(value=value):
                self.assertIsNone(codex(primary=used(value)).remaining_percent)
        self.assertIsNone(codex(primary=used(40, reset=NOW)).remaining_percent)
        self.assertIsNone(codex(primary=used(55), secondary={}).remaining_percent)
        self.assertEqual(codex(primary=used(100), secondary={}).remaining_percent, 0)

    def test_codex_prefers_default_bucket_and_splits_credits(self):
        data = {"rateLimits": {"limitId": "special", "primary": used(100)},
                "rateLimitsByLimitId": {"codex": {"primary": used(5)}}}
        self.assertEqual(parse_quota("codex-cli", data, NOW).remaining_percent, 95)
        del data["rateLimitsByLimitId"]
        with self.assertRaises(QuotaUnavailable):
            parse_quota("codex-cli", data, NOW)
        q = codex(credits={"balance": "9.25"})
        self.assertIsNone(q.remaining_percent)
        self.assertIn("9.25", q.detail)

    def test_quota_expires_at_earliest_window_boundary(self):
        soon = NOW + timedelta(seconds=30)
        q = codex(primary=used(10, reset=soon), secondary=used(95, 10080, NEXT))
        self.assertEqual(q.expires_utc, soon)
        self.assertEqual(q.reset_utc, NEXT)

    def test_zero_outlives_an_unrelated_shared_window_reset(self):
        soon, later = NOW + timedelta(seconds=30), NOW + timedelta(minutes=3)
        q = codex(primary=used(8, reset=soon), secondary=used(100, 10080, later))
        self.assertEqual((q.remaining_percent, q.expires_utc, q.reset_utc), (0, later, later))
        q = codex(primary=used(100, reset=soon), secondary=used(100, 10080, later))
        self.assertEqual((q.remaining_percent, q.expires_utc, q.reset_utc), (0, later, later))
        q = codex(primary=used(100, reset=NOW - timedelta(seconds=1)), secondary=used(100, 10080, later))
        self.assertEqual((q.remaining_percent, q.expires_utc, q.reset_utc), (0, later, later))

    def test_all_independent_pools_block_until_first_group_can_recover(self):
        first = NOW + timedelta(minutes=1)
        second = NOW + timedelta(minutes=2)
        third = NOW + timedelta(minutes=3)
        a = agy_group("A", 0, first, models="A")
        a["buckets"] += agy_group("A", 0, third)["buckets"]
        b = agy_group("B", 0, second, models="B")
        data = agy(a, b)
        q = parse_quota("antigravity-cli", data, NOW)
        self.assertEqual((q.remaining_percent, q.expires_utc, q.reset_utc), (0, second, second))
        model = parse_quota("antigravity-cli", data, NOW, "A")
        self.assertEqual((model.remaining_percent, model.expires_utc, model.reset_utc), (0, third, third))

    def test_claude_shared_and_model_scoped_quota(self):
        q = claude("Current session: 5% used · resets Jan 1, 2pm (UTC)\n"
                   "Current week (all models): 25% used · resets Jan 3, 4pm (UTC)\n"
                   "Current week (Fable): 100% used · resets Jan 3, 4pm (UTC)\n"
                   "100%  Local analysis of recent sessions", "Opus 5.5")
        self.assertEqual(q.remaining_percent, 75)
        self.assertEqual(q.reset_utc, datetime(2030, 1, 3, 16, tzinfo=UTC))
        self.assertIn("Fable", q.detail)
        self.assertNotIn("analysis", q.detail)

    def test_selected_claude_family_tightens_quota_or_blocks_only_its_own_model(self):
        report = "Current week (all models): 20% used\nCurrent week (Fable): 100% used"
        self.assertEqual(claude(report, "Claude Fable 5.5").remaining_percent, 0)
        self.assertEqual(claude(report, "claude-opus-5-5").remaining_percent, 80)
        for label in (None, "Automatic", "Fable-looking custom endpoint"):
            q = claude(report, label)
            self.assertIsNone(q.remaining_percent)
            self.assertIn("80%", q.detail)
        self.assertEqual(claude(report.replace("20% used", "100% used")).remaining_percent, 0)
        self.assertEqual(claude(report.replace("100% used", "5% used")).remaining_percent, 80)

    def test_model_lookup_is_conditional_local_and_failure_keeps_shared_details(self):
        from quota_reader import _fetch
        import json
        e = Endpoint(id="claude-cli", launch_target="claude.exe")
        report = {"is_error": False, "num_turns": 0, "result": "Current session: 5% used"}
        with patch("providers.read_cli_output", return_value=json.dumps(report)) as run:
            self.assertEqual(_fetch(e)["result"], report["result"])
        self.assertEqual(run.call_count, 1)
        report["result"] += "\nCurrent week (Fable): 90% used"
        with patch("providers.read_cli_output", side_effect=[json.dumps(report), RuntimeError("private diagnostic")]) as run:
            q = parse_quota(e.id, _fetch(e), NOW)
        self.assertEqual(run.call_args.args[0][-2:], ["--", "/model"])
        self.assertEqual(run.call_count, 2)
        self.assertIsNone(q.remaining_percent)
        self.assertIn("95%", q.detail)
        self.assertNotIn("private", q.detail)
        model = {"is_error": False, "num_turns": 0, "result": "Current model: `Fable 5.5`\nUsage: /model <name>"}
        with patch("providers.read_cli_output", side_effect=[json.dumps(report), json.dumps(model)]):
            self.assertEqual(parse_quota(e.id, _fetch(e), NOW).remaining_percent, 10)

    def test_claude_preceding_year_is_expired(self):
        self.assertIsNone(claude("Current session: 50% used · resets Dec 31, 11pm (UTC)").remaining_percent)
        self.assertIsNone(claude("Prompt tokens: 80% used").remaining_percent)

    def test_claude_native_cli_can_report_a_named_zone_instead_of_utc(self):
        with patch("quota_reader._cli_zone", return_value=timezone(timedelta(hours=-8))) as lookup:
            q = claude("Current session: 20% used · resets Jan 1, 6am (America/Los_Angeles)")
        lookup.assert_called_once_with("America/Los_Angeles")
        self.assertEqual(q.reset_utc, datetime(2030, 1, 1, 14, tzinfo=UTC))

    def test_claude_refuses_model_generated_and_error_output(self):
        for extra in ({"is_error": True, "num_turns": 0}, {"is_error": False, "num_turns": 1},
                      {"is_error": False, "num_turns": False}):
            with self.subTest(extra=extra), self.assertRaises(QuotaUnavailable):
                parse_quota("claude-cli", {"result": "Current session: 3% used", **extra}, NOW)

    def test_an_exhausted_group_does_not_block_independent_ones(self):
        groups = [agy_group("Group A", 0, models="Example, Other"), agy_group("Group B", .75, models="Example Plus")]
        data = agy(*groups)
        self.assertIsNone(parse_quota("antigravity-cli", data, NOW).remaining_percent)
        self.assertEqual(parse_quota("antigravity-cli", data, NOW, "Example").remaining_percent, 0)
        self.assertEqual(parse_quota("antigravity-cli", data, NOW, "example plus").remaining_percent, 75)
        self.assertIsNone(parse_quota("antigravity-cli", data, NOW, "Exam").remaining_percent)
        self.assertIsNone(parse_quota("antigravity-cli", agy(groups[0], groups[0]), NOW, "Other").remaining_percent)
        self.assertEqual(parse_quota("antigravity-cli", agy(agy_group("X", 0), agy_group("Y", 0)), NOW).remaining_percent, 0)

    def test_antigravity_unused_unknown_and_tiny_positive(self):
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        q = parse_quota("antigravity-cli", agy(agy_group("New", 1, epoch)), NOW)
        self.assertEqual(q.remaining_percent, 100)
        self.assertIsNone(q.reset_utc)
        q = parse_quota("antigravity-cli", agy(agy_group("New", .00005)), NOW)
        self.assertGreater(q.remaining_percent, 0)
        self.assertIn("<0.1%", q.detail)
        self.assertIsNone(parse_quota("antigravity-cli", agy(agy_group("New", 1.1)), NOW).remaining_percent)
        self.assertIsNone(parse_quota("antigravity-cli", agy({"name": "Empty"}, agy_group("Other", .7)), NOW).remaining_percent)

    def test_grok_does_not_confuse_purchase_credit_with_subscription(self):
        q = parse_quota("grok-cli", {"config": {"creditUsagePercent": 40, "currentPeriod": {"end": NEXT.isoformat()},
                        "prepaidBalance": {"val": 1250}}}, NOW)
        self.assertEqual((q.remaining_percent, q.reset_utc), (60, NEXT))
        self.assertIn("12.50", q.detail)
        q = parse_quota("grok-cli", {"config": {"prepaidBalance": {}}}, NOW)
        self.assertIsNone(q.remaining_percent)
        self.assertIn("0.00", q.detail)

    def test_legacy_grok_monthly_quota_and_missing_amount(self):
        data = {"config": {"monthlyLimit": {"val": 2000}, "used": {"val": 1500}, "onDemandUsed": {"val": 500}}}
        self.assertEqual(parse_quota("grok-cli", data, NOW).remaining_percent, 25)
        data["config"]["used"] = {}
        self.assertEqual(parse_quota("grok-cli", data, NOW).remaining_percent, 100)
        del data["config"]["used"]
        self.assertIsNone(parse_quota("grok-cli", data, NOW).remaining_percent)

    def test_hermes_uses_upstream_observation_time_and_shared_windows(self):
        data = {"provider": "anthropic", "fetched_at": NOW.isoformat(), "windows": [
            {"label": "Current week", "used_percent": 10}, {"label": "Opus week", "used_percent": 100}]}
        self.assertEqual(parse_quota("hermes-cli", data, NOW).remaining_percent, 90)
        self.assertIsNone(parse_quota("hermes-cli", data, NOW + timedelta(minutes=6)).remaining_percent)
        data["windows"] = [{"label": "Project tokens", "used_percent": 45}]
        self.assertIsNone(parse_quota("hermes-cli", data, NOW).remaining_percent)

    def test_gemini_desktop_uses_panel_age_and_per_window_values(self):
        data = {"age": "2 分钟前更新", "rows": ["当前用量已使用 10%重置时间：23:59",
                  "每周限额重置时间：1月3日17:40已使用 35%"]}
        q = parse_quota("gemini-desktop", data, NOW)
        self.assertEqual(q.remaining_percent, 65)
        self.assertEqual(q.observed_utc, NOW - timedelta(minutes=3))
        data["age"] = "16 分钟前更新"
        self.assertIsNone(parse_quota("gemini-desktop", data, NOW).remaining_percent)
        data["rows"] = [data["rows"][0], data["rows"][0]]
        with self.assertRaises(QuotaUnavailable):
            parse_quota("gemini-desktop", data, NOW)

    def test_gemini_english_panel_matches_chinese_readings_and_clock(self):
        from quota_reader import _PanelClock
        state = _PanelClock()
        local = datetime(2030, 1, 1, 10, 30).astimezone(UTC)
        report = {"age": "Updated 2 minutes ago", "rows": ["Current usage14% usedResets at 12:05 PM",
                  "Weekly limitResets Jan 3 at 12:15 AM 35% used"], "instance": [1, 2, 3]}
        first = parse_quota("gemini-desktop", report, local, panel_clock=state)
        self.assertEqual(first.observed_utc, local - timedelta(minutes=3))
        self.assertEqual(first.remaining_percent, 65)
        self.assertEqual(first.reset_utc, datetime(2030, 1, 3, 0, 15).astimezone(UTC))
        self.assertIn("01-01 12:05", first.detail)
        report.update(age="2 分钟前更新", rows=["每周限额重置时间：1月3日0:15已使用 35%", "当前用量已使用 14%重置时间：12:05"])
        duplicate = parse_quota("gemini-desktop", report, local + timedelta(minutes=1), panel_clock=state)
        self.assertEqual(duplicate.observed_utc, first.observed_utc)

    def test_gemini_english_date_formats_relative_ages_and_expiry(self):
        local = datetime(2029, 12, 31, 10, 0).astimezone(UTC)
        for weekly in ("Weekly limit35% usedResets January 3 at 7:15 PM",
                       "Weekly limitResets 3 Jan at 19:1535% used",
                       "Weekly limitResets Jan 3, 7:15\u202fPM35% used"):
            with self.subTest(weekly=weekly):
                report = {"age": "Last updated a minute ago", "rows": ["Current usage Resets at 3:40 PM14% used", weekly]}
                q = parse_quota("gemini-desktop", report, local)
                self.assertEqual(q.remaining_percent, 65)
                self.assertEqual(q.observed_utc, local - timedelta(minutes=2))
                self.assertEqual(q.reset_utc, datetime(2030, 1, 3, 19, 15).astimezone(UTC))
        for label, age in (("Updated just now", 60), ("Updated 3 secs ago", 4), ("Last updated an hour ago", 7200)):
            report["age"] = label
            q = parse_quota("gemini-desktop", report, local)
            self.assertEqual(q.observed_utc, local - timedelta(seconds=age))
            self.assertEqual(q.remaining_percent, 65 if age < 900 else None)

    def test_english_panel_rejects_missing_ambiguous_rows_and_malformed_reset(self):
        valid = "Current usage 15% used Resets at 5:40 PM"
        for invalid in ("Weekly limit 1% used", "Weekly limit Resets Jan 4 at 6:00 PM", valid,
                        "Weekly limit 5% used Resets Jan 4 at 15:00 PM",
                        "Weekly limit 5% used Resets 01/04 at 6:00 PM",
                        "Weekly limit 5% used Resets Jan 4 at 6:40 PM PST"):
            with self.subTest(invalid=invalid), self.assertRaises(QuotaUnavailable):
                parse_quota("gemini-desktop", {"age": "Updated just now", "rows": [valid, invalid]}, NOW)
        report = {"age": "Updated 2 minutes ago", "rows": [valid, "Weekly limit 35% used Resets Feb 31 at 4:15 PM"]}
        self.assertIsNone(parse_quota("gemini-desktop", report, NOW).remaining_percent)
        report["age"] = "Not updated 2 minutes ago"
        with self.assertRaises(QuotaUnavailable):
            parse_quota("gemini-desktop", report, NOW)

    def test_gemini_frozen_relative_age_cannot_extend_snapshot_lifetime(self):
        from quota_reader import _PanelClock
        state = _PanelClock()
        report = {"age": "4 分钟前更新", "rows": ["当前用量已使用 10%重置时间：23:59",
                  "每周限额重置时间：1月3日17:40已使用 35%"], "instance": [100, 500, 12345]}
        def sample(minutes):
            return parse_quota("gemini-desktop", report, NOW + timedelta(minutes=minutes), panel_clock=state)
        first = sample(0)
        self.assertEqual(first.remaining_percent, 65)
        self.assertEqual(sample(5).observed_utc, first.observed_utc)
        self.assertIsNone(sample(11).remaining_percent)
        # A copied/reordered accessibility tree produces exactly the same snapshot.
        report["rows"].reverse()
        self.assertEqual(sample(15).observed_utc, first.observed_utc)
        # The app's own age visibly resets to a non-overlapping interval.
        report["age"] = "刚刚更新"
        renewed = sample(16)
        self.assertEqual(renewed.remaining_percent, 65)
        self.assertGreater(renewed.observed_utc, first.observed_utc)
        # Fluctuating neighboring rounded labels cannot keep this report alive.
        for minute in range(17, 33):
            report["age"] = "刚刚更新" if minute % 2 else "1 分钟前更新"
            self.assertEqual(sample(minute).observed_utc, renewed.observed_utc)
        self.assertIsNone(sample(33).remaining_percent)
        # A certified, separate window is permitted an independent first sample.
        report["instance"] = [100, 501, 12345]
        self.assertEqual(sample(34).remaining_percent, 65)
        # A backwards OS clock cannot make evidence from the future usable.
        q = sample(32)
        self.assertIsNone(q.observed_utc)
        self.assertIsNone(q.remaining_percent)
        report["instance"] = None
        self.assertIsNone(sample(35).remaining_percent)

    def test_gemini_unchanged_reset_text_across_midnight_does_not_roll_forward(self):
        from quota_reader import _PanelClock
        state = _PanelClock()
        start = datetime(2030, 1, 1, 20, 0).astimezone(UTC)
        report = {"age": "刚刚更新", "rows": ["当前用量已使用 0%重置时间：20:03",
                  "每周限额重置时间：1月3日17:40已使用 10%"], "instance": [900, 800, 700]}
        first = parse_quota("gemini-desktop", report, start, panel_clock=state)
        self.assertEqual(first.remaining_percent, 90)
        for delay in (timedelta(minutes=4), timedelta(hours=26)):
            q = parse_quota("gemini-desktop", report, start + delay, panel_clock=state)
            self.assertIsNone(q.remaining_percent)
            self.assertEqual(q.observed_utc, first.observed_utc)
            self.assertIn("等待重置后的新读数", q.detail)

    def test_unavailable_adapter_is_isolated_and_never_shares_with_desktop(self):
        def fetch(e):
            if e.id == "grok-cli":
                raise TimeoutError
            return {"rateLimits": {"primary": used(25)}}
        entries = [Endpoint(id=name, available=True) for name in ("codex-cli", "chatgpt-desktop", "grok-cli")]
        with patch("quota_reader._fetch", side_effect=fetch) as probe:
            results = read(entries)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(set(results), {"codex-cli", "grok-cli"})
        self.assertEqual(results["codex-cli"].remaining_percent, 75)
        self.assertIsNone(results["grok-cli"].remaining_percent)
        self.assertIn("超时", results["grok-cli"].detail)

    def test_model_endpoints_share_a_single_read(self):
        data = agy(agy_group("Shared", .5, datetime.now(UTC) + timedelta(days=7), models="One, Two"))
        entries = [Endpoint(id="antigravity-cli", available=True)] + [
            Endpoint(id="antigravity-cli:" + n, available=True, model=n) for n in ("One", "Two")]
        with patch("quota_reader._fetch", return_value=data) as probe, \
                patch("providers.antigravity_quota_label", side_effect=lambda e: e.model):
            results = read(entries)
        self.assertEqual(probe.call_count, 1)
        self.assertEqual([q.remaining_percent for q in results.values()], [50, 50, 50])

    def test_disconnected_model_group_stays_blocked_until_confirmed_recovery(self):
        from router import Router
        now = datetime.now(UTC)
        reset = now + timedelta(hours=3)
        entries = [Endpoint(id="antigravity-cli", available=True, launch_target="A.exe")]
        for model, exe in (("one", "A.exe"), ("two", "A.exe"), ("other", "B.exe")):
            entries.append(Endpoint(id="antigravity-cli:" + model, model=model, available=True, launch_target=exe))
        before = agy(agy_group("First", 0, reset, "one"), agy_group("Second", .75, reset, "two"))
        after = agy(agy_group("First", .35, reset, "one"), agy_group("Second", 0, reset, "two"))
        failure = QuotaUnavailable("供应商查询失败")
        with tempfile.TemporaryDirectory() as tmp, patch("quota_reader._fetch", side_effect=[before, failure, after, failure]), \
                patch("providers.antigravity_quota_label", side_effect=lambda e: e.model):
            r = Router(pathlib.Path(tmp) / "preferences.json", clock=lambda: now,
                       discover=lambda: entries, read_quotas=read)
            def choice(model):
                return next(c for c in r.rank("编程") if c.endpoint.model == model)
            r.refresh()
            previous = choice("one").quota
            self.assertFalse(choice("one").eligible)
            self.assertEqual(choice("two").quota.remaining_percent, 75)
            r.refresh()
            blocked = choice("one")
            self.assertFalse(blocked.eligible)
            self.assertEqual((blocked.quota.remaining_percent, blocked.quota.observed_utc, blocked.quota.expires_utc),
                             (0, previous.observed_utc, previous.expires_utc))
            self.assertIn("供应商查询失败", blocked.quota.detail)
            self.assertIsNone(choice("two").quota.remaining_percent)
            self.assertNotIn("供应商查询失败", choice("other").quota.detail)
            r.refresh()
            self.assertTrue(choice("one").eligible)
            self.assertEqual(choice("one").quota.remaining_percent, 35)
            self.assertFalse(choice("two").eligible)
            now += timedelta(minutes=7)
            r.refresh()
            self.assertTrue(choice("two").eligible)
            self.assertIsNone(choice("two").quota.remaining_percent)


class EnglishQuotaTests(unittest.TestCase):
    def test_codex_credit_amount_window_units_and_reset(self):
        q = codex(primary=used(3, 10080, NEXT), secondary=used(0, 60), credits={"balance": "61413.4"})
        reset = NEXT.astimezone().strftime("%m-%d %H:%M")
        self.assertEqual(translate(q.detail), f"Account credits: 61,413.4\n7 days  97% remaining · Resets {reset}\n"
                                             "1 hour  100% remaining")
        self.assertEqual(translate(codex(primary=used(None, 1)).detail), "1 minute  Quota unknown")
        self.assertEqual(translate(codex(primary=used(100, 5, NOW)).detail),
                         "5 minutes  Awaiting a reading after the reset")

    def test_claude_windows_keep_model_and_unknown_scope(self):
        text = "Current session: 14% used\nCurrent week (all models): 58% used\nCurrent week (Fable): 88% used"
        known = translate(claude(text, "claude-opus-5-5[1m]").detail).splitlines()
        self.assertEqual(known, [
            "The CLI is using claude-opus-5-5[1m]. Routing uses the quota windows for this model.",
            "Current session  86% remaining", "Weekly limit for all models  42% remaining",
            "Fable weekly limit  12% remaining"])
        unknown = translate(claude(text).detail)
        self.assertIn("The CLI did not confirm the current model.", unknown)
        self.assertIn("The overall percentage is unavailable.", unknown)

    def test_antigravity_preserves_catalog_names_and_small_nonzero_quota(self):
        group = "Claude and GPT models"
        model = "Claude Opus 5.5 (Medium)"
        data = agy(agy_group(group, .00005, NEXT, model), agy_group("Gemini Models", 0))
        q = parse_quota("antigravity-cli", data, NOW, model)
        self.assertIn(f"{model} shares the quota for {group}.", translate(q.detail))
        self.assertIn("Claude and GPT models / weekly  <0.1% remaining", translate(q.detail))
        self.assertIn("Some model groups have no quota left.", translate(parse_quota("antigravity-cli", data, NOW).detail))
        self.assertEqual(translate("新组 / 原窗口  剩余 >99.9%"), "新组 / 原窗口  >99.9% remaining")

    def test_grok_money_hermes_provider_balance_and_raw_labels(self):
        q = parse_quota("grok-cli", {"config": {"prepaidBalance": {}, "creditUsagePercent": 74,
                        "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY"}}}, NOW)
        self.assertEqual(translate(q.detail), "Prepaid balance: USD 0.00\nWeekly limit  26% remaining")
        report = {"provider": "openrouter", "fetched_at": NOW.isoformat(),
                  "details": ["Credits balance: $23.50", "Credits balance: unlimited"]}
        self.assertEqual(translate(parse_quota("hermes-cli", report, NOW).detail),
                         "Current provider: openrouter · Account balance: $23.50 · Account balance: unlimited"
                         " · The provider did not report a remaining percentage.")
        report["windows"] = [{"label": "API key quota", "used_percent": 100}]
        self.assertIn("API key quota  0% remaining", translate(parse_quota("hermes-cli", report, NOW).detail))

    def test_stale_gemini_relative_age_and_sources(self):
        report = {"age": "21 分钟前更新", "rows": ["当前用量已使用 1%重置时间：23:59",
                  "每周限额重置时间：1月3日17:40已使用 1%"]}
        q = parse_quota("gemini-desktop", report, NOW)
        english = translate(q.detail)
        self.assertEqual(translate(q.source), "Gemini desktop · Official usage limits panel")
        self.assertIn("This reading has expired.", english)
        self.assertIn("The panel reports an update 21 minutes ago.", english)
        self.assertIn("Current usage  ", english)
        self.assertIn("Weekly limit  99% remaining", english)
        self.assertEqual(translate("面板显示刚刚更新。"), "The panel reports an update just now.")
        for raw, units in (("1 秒", "1 second"), ("2小时", "2 hours"), ("1天", "1 day")):
            self.assertEqual(translate("面板显示" + raw + "前更新。"), f"The panel reports an update {units} ago.")

    def test_provenance_diagnostics_and_unrecognized_lines_are_preserved(self):
        summary = "本次刷新未取得新读数，沿用上次核实的零额度。\r\n额度查询超时，可稍后刷新。\r\nProvider ID v2\r\n"
        self.assertEqual(translate(summary),
                         "No new reading was available. The last verified zero still applies.\r\n"
                         "The quota request timed out. Refresh to try again.\r\nProvider ID v2\r\n")
        self.assertEqual(translate("手工记录"), "Manual entry")
        for free_text in ("Original model reply", "原样保留我这句请求", "Prompt\r\n模型回答", "Codex · account/rateLimits/read"):
            self.assertIsNone(translate(free_text))


if __name__ == "__main__":
    unittest.main()
