import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

import autotune
import headless
from capabilities import OutputCurrentPolicy
from hypertune import OperatingPoint
from performance import OperatingHistory, _rolling_hours, history_report
from safety_governor import CoolingMonitor, CurrentForecast
from tests.test_safety_governor import window
from tests.test_sustained_search import tuner


NOW = 1800000000


def healthy(**changes):
    return window(**{"domain_hashrates_ghs": (500, 500, 500, 500), **changes})


class HistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "example.sqlite3")
        self.open()

    def open(self, context=None, now=NOW):
        self.log = OperatingHistory(self.path, context or {"device": "Gamma"}, now)
        self.addCleanup(self.log.close)

    def poll(self, second, accepted=0, **changes):
        info = dict(hashRate=2000, current=22000, power=32, temp=54, vrTemp=65, poolDifficulty=512,
                    sharesAccepted=accepted, sharesRejected=0, uptimeSeconds=5000 + second)
        info.update(changes)
        self.log.record(NOW + second, info, 22)

    def report(self, seconds, period="1h"):
        return history_report(self.path, NOW + seconds, period, self.log.live)

    def test_intake_map_matches_load_adjusted_temperature_and_robust_work(self):
        for i, (f, v, ghs, watts, offset) in enumerate([
                (1020, 1200, 2090, 32, 0), (1025, 1205, 2080, 34, .7),
                (1030, 1210, 2100, 33, 2), (1040, 1215, 2130, 33, 0),
                (1050, 1220, 2150, 33, 0), (1060, 1225, 2170, 33, 0)]):
            for n in range(2 if f == 1040 else 3):
                at = NOW - i * 600 - n * 180 - (604801 if f == 1050 else 0)
                context = "other" if f == 1060 else self.log.context
                self.log.db.execute("INSERT INTO windows VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                    (at, context, f, v, 15 + watts * .87 + offset, 60, watts,
                                     22, 23, 2400 if n == 0 and f == 1025 else ghs, ghs-10, None, 0))
        self.log._refresh_curve(NOW, healthy(asic_temp_c=49.8, power_w=40, vr_temp_c=60), None)
        self.assertEqual([(p["frequency_mhz"], p["voltage_mv"]) for p in
                          self.log.status()["intake_matches"]], [(1020, 1200), (1025, 1205)])
        self.assertFalse(self.log.best)
        self.log._refresh_curve(NOW, healthy(power_w=None), None)
        self.assertFalse(self.log.intake_matches)

    def test_wall_average_includes_offline_and_known_zero_but_flags_coverage(self):
        self.poll(0)
        self.poll(5, 1)
        self.poll(10, 2, hashRate=0)
        self.log.record(NOW + 15, None, None, recovery=True, restarting=True)
        self.poll(20, 3)
        data = self.report(20)
        h = data["summaries"]["1h"]
        self.assertEqual(h["hashing_ghs"], 2000)
        self.assertEqual(h["wall_ghs"], 1000)
        self.assertEqual(h["coverage_pct"], 75)
        self.assertEqual(h["zero_hash_seconds"], 5)
        self.assertEqual(h["offline_seconds"], 5)
        self.assertEqual(h["unknown_seconds"], 0)
        self.assertEqual(h["restarting_seconds"], 5)
        self.assertEqual(h["recovering_seconds"], 5)
        self.assertEqual(h["accepted"], 2)
        self.assertAlmostEqual(h["accepted_work_ghs"], 2 * 512 * 2**32 / 1e9 / 20, places=2)
        self.assertEqual(h["events"], {"outage": 1, "reconnected": 1})
        self.assertEqual(data["series"][0]["max_amps"], 22)

    def test_paused_time_counts_as_downtime_without_stale_mining_metrics(self):
        for t in range(0, 3601, 10):
            paused = t >= 1800
            self.poll(t, min(t, 1800) // 10, miningPaused=paused,
                      actualFrequency=50 if paused else 1000, coreVoltage=1200,
                      errorPercentage=135.7 if paused else 0.2, hashRate_1h=2300,
                      power=5 if paused else 35)
        report = self.report(3600)
        summary = report["summaries"]["1h"]
        self.assertEqual(summary["paused_seconds"], 1800)
        self.assertEqual(summary["wall_ghs"], 1000)
        self.assertEqual(summary["accepted"], 180)
        self.assertEqual(summary["watts"], 20)
        hour = report["hours"]["latest"]
        self.assertEqual(hour["phases"]["settled"]["error_pct"], 0.2)
        self.assertEqual(hour["point_seconds"], {"1000/1200": 1800})
        self.assertNotIn("axeos_ghs", hour)
        self.assertNotIn("first_display_227", report["hours"])

    def test_fully_paused_hour_has_no_error_rate_even_with_plausible_display(self):
        for t in range(0, 3601, 10):
            self.poll(t, miningPaused="true", errorPercentage=0.3)
        hour = self.report(3600)["hours"]["latest"]
        self.assertEqual(hour["wall_ghs"], 0)
        self.assertIsNone(hour["phases"]["settled"]["error_pct"])

    def test_stratum_rejection_difficulty_switch_and_counter_reset(self):
        self.poll(0, 51)
        self.poll(5, 52, sharesRejected=1)
        self.poll(10, 53, sharesRejected=1, poolDifficulty=1024, stratumConnected=False)
        self.poll(15, 1, uptimeSeconds=1)
        summary = self.report(15)["summaries"]["1h"]
        self.assertEqual(summary["rated"], 1)
        self.assertEqual(summary["accepted"], 2)
        self.assertEqual(summary["rejected"], 1)
        self.assertEqual(summary["reject_pct"], 33.333)
        self.assertEqual(summary["events"]["share_counter_reset"], 1)
        self.assertEqual(summary["pool_down_seconds"], 5)
        self.assertAlmostEqual(summary["useful_ghs"], 2000 * 2 / 3 * 2 / 3, places=2)

    def test_no_credit_for_gaps_missing_or_impossible_data(self):
        self.poll(0)
        self.poll(60, 100, hashRate="nan")
        self.poll(65, 100, hashRate=1e30)
        self.poll(70, 100)
        h = self.report(70)["summaries"]["1h"]
        self.assertEqual(h["wall_ghs"], 0)
        self.assertEqual(h["unknown_seconds"], 70)
        self.assertEqual(h["accepted"], 0)

    def test_partial_chart_buckets_and_cross_minute_coverage(self):
        for i in range(3, 3660, 5):
            self.poll(i, i // 5)
        report = self.report(3658)
        for slot in report["series"]:
            self.assertEqual(slot["coverage_pct"], 100)
            self.assertEqual(slot["wall_ghs"], 2000)
        summary = report["summaries"]["1h"]
        self.assertEqual(summary["counter_coverage_pct"], 100)
        self.assertEqual(summary["difficulty_coverage_pct"], 100)

    def test_minute_restart_does_not_backfill_or_double_count(self):
        for i in range(0, 26, 5):
            self.poll(i, i // 5)
        self.log.close()
        self.open(now=NOW + 35)
        for i in range(35, 91, 5):
            self.poll(i, i // 5)
        h = self.report(90)["summaries"]["6h"]
        self.assertEqual(h["unknown_seconds"], 10)
        self.assertEqual(h["accepted"], 16)
        self.assertAlmostEqual(h["wall_ghs"], 2000 * 80 / 90, places=2)
        self.log.close()
        self.assertEqual(h, self.report(90)["summaries"]["6h"])

    def test_bounded_chart_and_retention(self):
        for second in range(0, 7201, 5):
            self.poll(second, second // 5)
        for period in ("1h", "6h", "24h", "7d"):
            self.assertLessEqual(len(self.report(7200, period)["series"]), 181)
        h = self.report(7200)["summaries"]
        self.assertEqual(h["1h"]["accepted"], 720)
        self.assertEqual(h["24h"]["accepted"], 1440)
        self.log.close()
        self.open(now=NOW + 8 * 86400)
        self.assertEqual(self.log.db.execute("SELECT COUNT(*) FROM minutes").fetchone()[0], 0)

    def test_complete_hour_counts_zero_hash_and_excludes_live_partial_minute(self):
        for t in range(0, 3600, 5):
            self.poll(t, t // 5, hashRate=0 if t < 60 else 2100, sharesRejected=int(t >= 10))
        self.assertIsNone(self.report(3595)["hours"]["best"])
        self.poll(3600, 720, hashRate=5000, sharesRejected=1)
        self.poll(3605, 721, hashRate=5000, sharesRejected=1)
        hours = self.report(3605)["hours"]
        h = hours["latest"]
        self.assertEqual(h, hours["best"])
        self.assertEqual(h, hours["current"])
        self.assertEqual(h["end"], NOW + 3600)
        self.assertEqual(h["zero_hash_seconds"], 60)
        self.assertEqual(h["wall_ghs"], 2065)
        self.assertEqual(h["useful_ghs"], round(2065 * 720 / 721, 2))
        self.assertEqual((h["accepted"], h["rejected"]), (720, 1))
        self.assertIsNone(hours["earlier"])
        self.assertIsNone(hours["change_ghs"])

    def test_one_bad_interval_or_counter_reset_disqualifies_record(self):
        for t in range(0, 3601, 5):
            if t not in (900, 905):
                self.poll(t, t // 5 if t < 1800 else (t - 1800) // 5)
        hours = self.report(3600)["hours"]
        self.assertIsNone(hours["best"])
        self.assertFalse(hours["latest"]["complete"])
        self.assertLess(hours["latest"]["counter_coverage_pct"], hours["latest"]["coverage_pct"])
        self.assertIsNone(hours["latest"]["useful_ghs"])
        for t in range(3605, 5401, 5):
            self.poll(t, (t - 1800) // 5)
        self.assertEqual(self.report(5400)["hours"]["best"]["useful_ghs"], 2000)

    def test_first_poll_after_boundary_has_a_bounded_grace_period(self):
        for t in range(0, 3656, 5):
            self.poll(t, t // 5)
        h = self.report(3662)["hours"]["latest"]
        self.assertTrue(h["complete"])
        self.assertEqual(h["end"], NOW + 3600)
        h = self.report(3668)["hours"]["latest"]
        self.assertFalse(h["complete"])
        self.assertEqual(h["end"], NOW + 3660)

    def test_hour_eligibility_checks_unrounded_seconds_and_requires_shares(self):
        rows = {i * 60: dict(gh=120000, pool_gh=120000, observed=60, counter_seconds=60,
                             hashing=60, accepted=0) for i in range(60)}
        self.assertIsNone(_rolling_hours(rows, 3600)["best"])
        rows[0].update(accepted=5, observed=59.999)
        self.assertIsNone(_rolling_hours(rows, 3600)["best"])
        rows[0].update(observed=60, counter_seconds=59.999)
        self.assertIsNone(_rolling_hours(rows, 3600)["best"])

    def test_compare_complete_old_and_new_hours_without_mixing_or_guessing_clocks(self):
        rows = {}
        for i in range(120):
            gh = 60 * (2000 if i < 60 else 2150)
            rows[i * 60] = dict(gh=gh, pool_gh=gh, observed=60, counter_seconds=60,
                                hashing=60, accepted=10)
            if i >= 60:
                rows[i * 60].update(tracked=60, clock_1065=50, changing=10)
        mixed = _rolling_hours(rows, 5400)
        self.assertEqual(mixed["latest"]["controller"], "mixed")
        self.assertIsNone(mixed["current"])
        self.assertEqual(mixed["best"]["useful_ghs"], 2000)
        hours = _rolling_hours(rows, 7200)
        self.assertEqual(hours["previous"], hours["earlier"])
        self.assertEqual(hours["best"], hours["current"])
        self.assertEqual(hours["change_ghs"], 150)
        self.assertEqual(hours["latest"]["confirmed_seconds"], {"1065": 3000})
        self.assertIsNone(hours["earlier"]["confirmed_seconds"])
        self.assertIsNone(hours["earlier"]["changing_seconds"])

    def test_exact_overlapping_decision_hours_survive_close_and_include_failed_attempts(self):
        point = OperatingPoint(1065, 1300)
        for t in range(0, 3621, 5):
            info = dict(hashRate=1900 if t < 60 else 2200, sharesAccepted=t // 5,
                        sharesRejected=int(t >= 25), uptimeSeconds=2000 + t)
            self.log.record(NOW + t, info, 24, changing=5 <= t < 30,
                            confirmed_clock=1065 if t < 1800 else 1070)
            if t == 0:
                self.log.decision(NOW + 2.5, point, dispatched=True)
            if t == 15:
                self.log.decision(NOW + 19, point, dispatched=False)
            if t == 3605:
                decisions = self.report(t)["hours"]["decisions"]
                self.assertIsNone(decisions[0]["result"])
                self.assertTrue(decisions[0]["pending"])
                self.assertTrue(decisions[1]["result"]["complete"])
        self.log.close()
        decisions = self.report(3620)["hours"]["decisions"]
        second, first = (entry["result"] for entry in decisions)
        self.assertEqual(first["end"], NOW + 3602.5)
        self.assertEqual(first["changing_seconds"], 27.5)
        self.assertEqual(first["confirmed_seconds"], {"1065": 1770, "1070": 1802.5})
        self.assertEqual(first["wall_ghs"], round(2200 - 300 * 57.5 / 3600, 2))
        self.assertEqual(first["rejected"], 1)
        self.assertEqual(second["changing_seconds"], 11)
        self.assertEqual(second["wall_ghs"], round(2200 - 300 * 41 / 3600, 2))
        self.assertEqual(second["accepted"], 720)
        self.assertFalse(self.log._boundaries)

    def test_restarting_cannot_complete_a_pending_decision_or_extend_missing_samples(self):
        self.poll(0)
        self.log.decision(NOW + 1, OperatingPoint(1065, 1300), dispatched=True)
        self.poll(5, 1)
        self.log.close()
        self.open(now=NOW + 15)
        self.assertFalse(self.report(15)["hours"]["decisions"][0]["pending"])
        for t in range(15, 3611, 5):
            self.poll(t, t // 5)
        hours = self.report(3610)["hours"]
        self.assertIsNone(hours["decisions"][0]["result"])
        self.assertIsNone(hours["best"])

    def test_history_reads_an_earlier_database_without_migrating_it(self):
        self.poll(0)
        self.poll(5, 1)
        self.log.db.execute("DROP TABLE decision_hours")
        self.assertEqual(self.report(5)["hours"]["decisions"], [])
        self.assertIsNone(self.log.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='decision_hours'").fetchone())

    def test_only_qualified_and_measured_settings_get_clock_credit(self):
        c = tuner()
        info = dict(frequency=1000, actualFrequency=1000, coreVoltage=1200, coreVoltageActual=1200)
        self.assertIsNone(autotune._confirmed_clock(c, info))
        c.maximum_champion = c.champion
        self.assertEqual(autotune._confirmed_clock(c, info), 1000)
        for changes in (dict(actualFrequency=None), dict(coreVoltage=1195),
                        dict(actualFrequency=985), dict(frequency=1005), dict(coreVoltageActual=900)):
            self.assertIsNone(autotune._confirmed_clock(c, dict(info, **changes)))
        c.voltage_bridge_origin = OperatingPoint(1000, 1195)
        self.assertIsNone(autotune._confirmed_clock(c, info))

    def qualify(self, i, **kwargs):
        return self.log.qualify(NOW + 180*i, healthy(**kwargs), eligible=True, uptime=4000 + i*180,
                                allow_checkpoint=True)

    def test_single_use_checkpoint_qualified_bands_and_context_isolation(self):
        for i in range(3):
            self.qualify(i)
        self.assertEqual(self.log.best["ghs"], 2020)
        self.assertTrue(self.log.status()["checkpoint_ready"])
        self.log.close()
        self.open(now=NOW + 380)
        self.assertEqual(self.log.checkpoint["freq"], 1000)
        self.log.close()
        self.open(now=NOW + 389)
        self.assertIsNone(self.log.checkpoint)
        self.qualify(3)
        self.assertEqual(len(self.log.points), 1)
        self.qualify(4, asic_temp_c=64)
        self.assertEqual(self.log.points, [])
        self.qualify(5)
        self.log.close()
        self.open({"device": "firmware changed"}, now=NOW + 902)
        self.assertIsNone(self.log.checkpoint)
        self.qualify(6)
        self.assertFalse(self.log.points)
        self.assertIsNone(self.log.best)

    def test_degraded_cooling_compares_same_power_and_point(self):
        for i in range(3):
            self.qualify(i)
        baseline = self.qualify(26, asic_temp_c=61, vr_temp_c=76)
        monitor = CoolingMonitor()
        for _ in range(2):
            monitor.compare(healthy(asic_temp_c=65, vr_temp_c=80), baseline)
        self.assertIn("airflow", monitor.warning)
        self.assertIsNone(self.qualify(27, power_w=41))
        monitor.compare(healthy(), baseline)
        self.assertFalse(monitor.warning)

    def test_a_warm_room_alone_is_not_a_cooling_fault(self):
        """December 27: twelve warnings in nine hours, 5 to 6 C above readings from a cooler week."""
        monitor = CoolingMonitor()
        baseline = dict(asic_c=53, vr_c=66, watts=35)
        for n in range(4):
            monitor.compare(healthy(asic_temp_c=59, vr_temp_c=74), baseline, now=n * 200, warmth=(17.3, 16.1))
        self.assertFalse(monitor.warning)

    def test_sudden_warming_is_reported_and_stays_until_it_cools_or_ages(self):
        monitor = CoolingMonitor()
        def window(now, warmth, baseline=None):
            monitor.compare(healthy(), baseline, now=now, warmth=warmth)
            return monitor.warning
        self.assertFalse(window(0, (18.8, 16.0)))
        self.assertIn("faster than a room", window(200, (18.9, 16.0)))
        # Two hours later the fault is the new normal. The start is remembered.
        self.assertTrue(window(9000, (18.9, 18.9)))
        self.assertTrue(window(9200, None))
        self.assertFalse(window(9400, (17.4, 18.9)))
        window(20000, (18.9, 16.0))
        self.assertTrue(window(20200, (18.9, 16.0)))
        self.assertTrue(window(20200 + 6 * 3600 - 1, (18.9, 18.9)))
        self.assertFalse(window(20200 + 6 * 3600, (18.9, 18.9)))

    def test_one_warm_window_or_a_gap_is_not_enough(self):
        monitor = CoolingMonitor()
        for now, warmth in ((0, (18.9, 16.0)), (200, (18.0, 16.0)), (400, (18.9, 16.0)), (600, None),
                            (800, (18.6, 16.0))):
            monitor.compare(healthy(), None, now=now, warmth=warmth)
            self.assertFalse(monitor.warning, now)

    def test_a_large_loss_is_compared_although_it_raises_the_power(self):
        for n in range(3):
            self.qualify(n)
        base = healthy()
        self.assertIsNotNone(self.qualify(30, power_w=base.power_w * 1.08))
        self.assertIsNone(self.qualify(31, power_w=base.power_w * 1.17))

    def minutes(self, end, count, asic, watts, settled=60):
        for i in range(count):
            start = int(end // 60) * 60 - 60 * (i + 1)
            self.log.db.execute("INSERT OR REPLACE INTO minutes VALUES (?,?)", (start, json.dumps({
                "settled_seconds": settled, "asic_c": asic * 60, "asic_c_seconds": 60,
                "watts": watts * 60, "watts_seconds": 60})))

    def test_warmth_removes_the_load_and_needs_both_ends(self):
        now = 1784232000 + 86400
        self.minutes(now, 5, 57.0, 43.0)
        self.assertIsNone(self.log.warmth(now))
        self.minutes(now - 6700, 12, 52.0, 41.0)
        current, earlier = self.log.warmth(now)
        self.assertAlmostEqual(current - earlier, 5 - .87 * 2)
        # A climb changes the load too much for the simple slope.
        self.minutes(now - 6700, 12, 45.0, 37.0)
        self.assertIsNone(self.log.warmth(now))
        self.minutes(now - 6700, 12, 52.0, 41.0, settled=20)
        self.assertIsNone(self.log.warmth(now))

    def test_low_quality_telemetry_cannot_seed_history(self):
        for i, update in enumerate(({"rejected_delta": 1}, {"domain_hashrates_ghs": None},
                                    {"output_current_max_a": None}, {"sample_count": 5},
                                    {"window_kind": "diagnostic"}, {"valid": False})):
            self.qualify(i, **update)
        self.assertFalse(self.log.points)
        self.assertIsNone(self.log.best)
        self.assertFalse(self.log.status()["checkpoint_ready"])

    def test_broken_store_disables_history_without_disabling_control(self):
        self.log.close()
        self.open()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE windows")
        self.qualify(1)
        self.assertIn("unavailable", self.log.error)
        self.poll(1)
        self.assertIsNone(self.log.db)

    def test_history_api_scopes_access_to_configured_device(self):
        mac = "AA:BB:CC:DD:EE:01"
        cfg = dict(logs_dir=os.path.dirname(self.path), miners=[dict(mac=mac, ip="192.0.2.10")])
        self.poll(0, stratumPassword="do-not-store")
        self.poll(5)
        client = headless.app.test_client()
        with (patch.object(autotune, "load_config", return_value=cfg),
              patch.dict(autotune._active_histories, {autotune.canonical_device_id(mac): self.log}),
              patch("autotune.time.time", return_value=NOW + 5)):
            data = client.get("/api/performance/192.0.2.10?period=1h")
            self.assertEqual(data.status_code, 200)
            self.assertEqual(data.json["summaries"]["1h"]["wall_ghs"], 2000)
            self.assertNotIn("do-not-store", json.dumps(data.json))
            self.assertEqual(client.get("/api/performance/bad").status_code, 400)
            self.assertEqual(client.get("/api/performance/192.0.2.10?period=bad").status_code, 400)


class ForecastTests(unittest.TestCase):
    def test_fresh_headroom_and_historical_veto(self):
        model = CurrentForecast()
        sample = healthy(output_current_max_a=24.2)
        self.assertEqual(model.safe_step(sample, 25, 5, OutputCurrentPolicy()), 15)
        model.fit([dict(frequency_mhz=f, voltage_mv=1200, windows=3, peak_a=a)
                   for f, a in ((975, 22.8), (1000, 24.2))])
        # A 10 MHz step projects above 25 A with the measured trend and reserve.
        self.assertEqual(model.safe_step(sample, 25, 5, OutputCurrentPolicy()), 5)
        self.assertEqual(model.for_window(sample, 995, 1200), 24.2)
        self.assertGreater(model.for_window(sample, 995, 1205), 24.2)
        self.assertEqual(model.safe_step(healthy(output_current_max_a=24.91), 5, 5, OutputCurrentPolicy()), 0)

    def test_close_to_warning_the_last_quarter_amp_is_reserved(self):
        model = CurrentForecast()
        self.assertLess(model.predict(24.60, 1000, 1185, 1005, 1185), 25)
        self.assertGreater(model.predict(24.65, 1000, 1185, 1005, 1185), 25)
        self.assertEqual(model.predict(24.95, 1000, 1185, 995, 1185), 24.95)

    def test_rapid_heating_and_interrupted_sequences(self):
        monitor = CoolingMonitor()
        def tick(n, watts=35, asic=50, vr=60, settled=True):
            return monitor.sample(n, OperatingPoint(1000, 1200), asic, vr, watts,
                                  max_temp=68, max_vr=90, settled=settled)
        for i in range(5):
            self.assertIsNone(tick(5*i, asic=50+i, vr=60+i))
        self.assertIn("rapid heating", tick(25, asic=55, vr=65))
        for i in range(6):
            self.assertIsNone(tick(50+i*5, asic=50+i, vr=60+i, settled=False))
        self.assertIsNone(tick(95, asic=65, vr=76))
        self.assertIsNone(tick(100, vr=None))


if __name__ == "__main__":
    unittest.main()
