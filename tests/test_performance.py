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
from performance import OperatingHistory, history_report
from safety_governor import CoolingMonitor, CurrentForecast
from tests.test_safety_governor import window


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
            monitor.compare(healthy(asic_temp_c=61, vr_temp_c=76), baseline)
        self.assertIn("airflow", monitor.warning)
        self.assertIsNone(self.qualify(27, power_w=39))
        monitor.compare(healthy(), baseline)
        self.assertFalse(monitor.warning)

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
