import os
import sqlite3
import tempfile
import unittest

from performance import OperatingHistory, history_report
from silicon import DAY, MEMORY_DAYS, silicon_report
from capabilities import OutputCurrentPolicy
from hypertune import OperatingPoint
from tests.test_sustained_search import sample, tick, tuner
from tests.test_timing_margin import controller as timing_controller


NOW = 1800000000
DEVICE = "mac:020000000001"


class ChipProfileTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = os.path.join(root.name, "measurements.sqlite3")
        self.open()

    def open(self, now=NOW, **changes):
        ctx = dict(identity=DEVICE, device={"firmware": "v2.15.4"}, cooling="stock", limits={"power_w": 40})
        ctx.update(changes)
        self.history = OperatingHistory(self.path, ctx, now, learn_silicon=True)
        self.addCleanup(self.history.close)
        self.chip = self.history.silicon

    def record(self, at=NOW, f=1010, v=1200, eligible=True, failed=(), **changes):
        o = sample(f, v, **changes)
        self.history.qualify(at, o, eligible=eligible and not failed, allow_checkpoint=True)
        risk = self.chip.observe(self.history.db, self.history.context, at, o, eligible=eligible,
                                 qualified=self.history.last_qualified, failed_gates=failed, error_limit=1)
        self.assertIsNone(self.chip.warning)
        return risk

    def report(self, when=NOW+86400):
        return history_report(self.path, when, device=DEVICE, profile=self.chip.key)["silicon"]

    def fail_domain(self, at=NOW, **values):
        self.record(at, domain_hashrates_ghs=(505, 510, 0, 511), domain_min_max_ratio=0,
                    collapsed_domain_indexes=(2,), failed=("domain_balance",), **values)

    def suggestions(self, now=NOW+720, temp=50, **limits):
        bounds = dict(max_mhz=1200, max_mv=1340, max_watts=43.56, warning_a=29.5)
        return self.chip.retest_points(self.history.db, now, sample(1000, asic_temp_c=temp),
                                       **{**bounds, **limits})

    def test_hints_survive_limit_edits_only_for_the_same_board_and_profile(self):
        self.record()
        self.record(NOW+180)
        self.assertFalse(self.suggestions())
        self.record(NOW+360)
        self.assertEqual(self.suggestions(), ((1010, 1200),))
        self.open(limits={"power_w": 44})
        self.assertEqual(self.suggestions(), ((1010, 1200),))
        self.assertIsNone(self.history.checkpoint)
        for changed in (dict(identity="mac:020000000002"), dict(device={"firmware": "other"}),
                        dict(cooling="external"), dict(criteria="other"), dict(fan=False)):
            with self.subTest(**changed):
                self.open(**changed)
                self.assertFalse(self.suggestions())

    def test_positive_history_stays_inside_age_temperature_and_live_limits(self):
        for i in range(3):
            self.record(NOW + 180*i)
        self.assertEqual(self.suggestions(), ((1010, 1200),))
        for bad in (dict(max_mhz=1000), dict(max_mv=1195), dict(warning_a=23.6),
                    dict(max_watts=35), dict(temp=55), dict(now=NOW+8*DAY),
                    dict(now=NOW+300)):
            with self.subTest(**bad):
                self.assertFalse(self.suggestions(**bad))
        self.open(limits={"power_w": 44})
        self.fail_domain(NOW+540, asic_temp_c=55)
        self.assertFalse(self.suggestions(temp=40))
        for i in range(3):
            self.record(NOW+720+180*i)
        self.assertEqual(self.suggestions(NOW+1200), ((1010, 1200),))

    def test_three_consecutive_windows_and_lowest_verified_voltage(self):
        self.record()
        self.record(NOW+180)
        self.assertIsNone(self.report()["best"])
        self.history.invalidate()
        self.record(NOW+360)
        self.assertIsNone(self.report()["best"])
        for i in range(3, 8):
            self.record(NOW+i*180, v=1195 if i >= 5 else 1200)
        rows = self.report()["points"]
        self.assertEqual([r["state"] for r in rows], ["confirmed", "confirmed"])
        self.assertEqual([r["lowest_confirmed"] for r in rows], [True, False])
        self.assertEqual(rows[0]["voltage_mv"], 1195)
        self.assertEqual(rows[0]["good"], 3)
        self.fail_domain(NOW+1500, v=1195)
        low = self.report()["points"][0]
        self.assertEqual(low["state"], "recheck")
        self.assertEqual(low["weak_domains"], [3])
        self.assertEqual(low["clean_pct"], 75)
        self.assertEqual(self.report()["best"]["voltage_mv"], 1200)

    def test_approach_uses_own_confirmed_neighbor_without_enlarging_any_step(self):
        for i in range(3):
            self.record(NOW+180*i, f=1010)
        self.fail_domain(NOW+540, f=1025)
        c = tuner()
        c.chip_caution = self.record(NOW+720, f=1000)
        self.assertEqual(c.chip_caution["confirmed_below_mhz"], 1010)
        for step in range(26):
            self.assertLessEqual(c.chip_step(sample(1000).point, step), step)
        self.assertEqual(c.chip_step(sample(1000).point, 25), 10)
        self.assertEqual(c.chip_step(sample(1000).point, 5), 5)
        self.assertEqual(c.chip_step(sample(1000, 1205).point, 25), 25)
        c.chip_caution = self.record(NOW+900, f=1000, asic_temp_c=55)
        self.assertIsNone(c.chip_caution["confirmed_below_mhz"])
        self.assertEqual(c.chip_step(sample(1000).point, 25), 20)
        c.policy.sustained_search_enabled = False
        self.assertEqual(c.chip_step(sample(1000).point, 25), 25)

    def test_same_model_different_history_changes_only_one_comparison(self):
        self.fail_domain()
        self.history.close()
        self.open(NOW+5)
        first, second = tuner(), tuner()
        first.chip_caution = self.record(NOW+180, f=1000)
        self.assertEqual(first.chip_caution["frequency_mhz"], 1010)
        self.assertIsNone(silicon_report(self.history.db, "mac:020000000002", NOW+181))
        self.assertEqual(first.chip_step(sample(1000).point, 25), 5)
        self.assertEqual(first.chip_step(sample(1000).point, 0), 0)
        self.assertEqual(first.chip_step(sample(1000, 1205).point, 25), 25)
        for c in (first, second):
            result = tick(c, 1000)
            self.assertEqual(result.point.voltage_mv, 1200)
            self.assertEqual(result.point.frequency_mhz, 1005)
        self.assertEqual(first.status()["sustained_search"]["target_mhz"], 1005)
        self.assertEqual(second.status()["sustained_search"]["target_mhz"], 1025)
        self.assertEqual(first.recheck_required, 12)
        self.assertEqual(second.recheck_required, 6)

    def test_cooling_voltage_age_and_real_reconfirmation_release_only_extra_caution(self):
        self.record(error_pct=2.2, failed=("error_limit",))
        self.assertEqual(self.record(NOW+180, f=1000)["reason"], "high errors")
        self.assertIsNone(self.record(NOW+360, f=1000, v=1205))
        self.assertIsNone(self.record(NOW+540, f=1000, asic_temp_c=40, vr_temp_c=45))
        self.assertIsNotNone(self.record(NOW+720, f=1000, asic_temp_c=40, vr_temp_c=49))
        self.assertIsNone(self.record(NOW+8*DAY, f=1000))
        self.fail_domain(NOW+9*DAY)
        for i in (1, 2, 3):
            self.record(NOW+9*DAY+180*i)
        self.assertIsNone(self.record(NOW+9*DAY+720, f=1000))
        self.assertEqual(self.report(NOW+10*DAY)["best"]["frequency_mhz"], 1010)

    def test_only_complete_trustworthy_evidence_counts(self):
        for i, bad in enumerate((
                dict(window_kind="diagnostic"), dict(valid=False), dict(accepted_delta=0),
                dict(rejected_delta=2), dict(sample_count=7), dict(eligible=False),
                dict(actual_frequency_mhz=950), dict(actual_voltage_mv=1001),
                dict(output_current_max_a=None), dict(fault_active=True),
                dict(domain_hashrates_ghs=(0, 0, 0, 0)), dict(mining_paused=True),
                dict(error_pct=5, failed=("input_voltage", "error_limit")),
                dict(domain_hashrates_ghs=(500, 500)), dict(error_pct=0.8))):
            self.record(NOW+180*i, **bad)
        self.assertEqual(self.report()["count"], 0)

    def test_passive_measurements_cannot_create_a_restart_proof(self):
        for i in range(3):
            at = NOW + 180*i
            o = sample(1000)
            self.history.qualify(at, o, eligible=True, allow_checkpoint=False, uptime=3600)
            self.chip.observe(self.history.db, self.history.context, at, o, eligible=True,
                              qualified=self.history.last_qualified, failed_gates=(), error_limit=1)
        self.assertEqual(self.report()["best"]["frequency_mhz"], 1000)
        self.assertFalse(self.history.status()["checkpoint_ready"])
        self.assertIsNone(self.history.best)
        self.history.close()
        self.open(NOW+550)
        self.assertIsNone(self.history.checkpoint)

    def test_observe_worker_learns_from_accepted_work_without_writing(self):
        import autotune
        from tests.test_safety_governor import WorkerTests

        worker = WorkerTests()
        worker.setUp()
        self.addCleanup(worker.doCleanups)
        worker.miner["mode"] = "observe"
        worker.info.update(version="v2.15.4", sharesAccepted=10, sharesRejected=0, uptimeSeconds=4000)

        def poll(_):
            worker.info["sharesAccepted"] += 1
            worker.info["uptimeSeconds"] += 5

        worker.run_polls(118, on_poll=poll)
        path = autotune._history_path(worker.cfg["logs_dir"], worker.miner["mac"])
        report = history_report(path, worker.now, device=worker.miner["device_id"])
        self.assertEqual(report["silicon"]["best"]["frequency_mhz"], 800)
        self.assertEqual(worker.writes, [])
        self.assertEqual(worker.restarts, [])
        self.assertEqual(worker.pauses, [])

    def test_context_changes_and_history_expiry(self):
        self.fail_domain()
        self.history.close()
        self.open(NOW+1, limits={"power_w": 39})
        self.assertEqual(self.report()["count"], 1)
        self.assertIsNone(self.record(NOW+180, f=1000))
        self.history.close()
        for change in (dict(device={"firmware": "v2.15.5"}), dict(cooling="different"),
                       dict(identity="mac:020000000002")):
            self.open(NOW+200, **change)
            self.assertEqual(self.report()["count"], 0)
            self.history.close()
        self.open(NOW+(MEMORY_DAYS+1)*DAY)
        self.assertEqual(self.history.db.execute("SELECT count(*) FROM silicon_daily").fetchone()[0], 0)

    def test_domain_loss_at_zero_errors_can_retreat_to_recent_clean_clock(self):
        self.record(f=900, v=1225, asic_temp_c=38.3, vr_temp_c=37.5)
        broken = sample(920, 1225, domain_hashrates_ghs=(464, 0, 0, 457),
                        domain_min_max_ratio=0, collapsed_domain_indexes=(1, 2),
                        median_hashrate_ghs=919, error_pct=0, asic_temp_c=40.8, vr_temp_c=43.8)
        at = NOW+1500
        self.chip.observe(self.history.db, self.history.context, at, broken,
                          eligible=True, qualified=False, failed_gates=("domain_balance", "vr_temperature_trend"),
                          error_limit=1)
        self.assertEqual(self.report()["points"][0]["weak_domains"], [2, 3])
        prior = self.chip.recent_retreat(self.history.db, self.history.context, at, broken)
        self.assertEqual(prior, 900)
        timing = timing_controller(output_current_policy=OutputCurrentPolicy())
        timing.derating = {"origin_voltage_mv": 1225, "reason": "Thermal rollback."}
        decision = timing.observe(broken, active_mode=True, can_adjust=True, now=at, retreat_frequency=prior)
        self.assertEqual(decision.point, OperatingPoint(900, 1225))
        self.assertIn("recent clean", decision.reason)
        timing.episode_cooldowns["900:1225"] = {"cooldown_until_epoch": at+1000}
        blocked = timing.observe(broken, active_mode=True, can_adjust=True, now=at+180, retreat_frequency=prior)
        self.assertEqual(blocked.point, OperatingPoint(915, 1225))

    def test_retreat_never_uses_stale_hotter_other_voltage_or_failed_points(self):
        self.record(f=900, v=1225)
        read = self.chip.recent_retreat
        db, context = self.history.db, self.history.context
        def loss(f=920, v=1225, **kwargs):
            return sample(f, v, collapsed_domain_indexes=(1, 2), **kwargs)
        for o in (loss(f=930), loss(v=1230), loss(vr_temp_c=58), loss(asic_temp_c=51),
                  loss(window_kind="diagnostic"), loss(sample_count=10), sample(920, 1225)):
            self.assertIsNone(read(db, context, NOW+200, o))
        self.assertIsNone(read(db, "different", NOW+200, loss()))
        self.assertIsNone(read(db, context, NOW+3601, loss()))
        self.fail_domain(NOW+300, f=900, v=1225)
        self.assertIsNone(read(db, context, NOW+600, loss()))

    def test_retreat_cannot_override_normal_protection_or_voltage_trial(self):
        o = sample(920, 1225, domain_min_max_ratio=0, collapsed_domain_indexes=(1, 2),
                   domain_hashrates_ghs=(460, 0, 0, 460))
        for bad in (935, 920, 890, 0, None):
            timing = timing_controller(output_current_policy=OutputCurrentPolicy())
            timing.derating = {"origin_voltage_mv": 1225}
            result = timing.observe(o, active_mode=True, can_adjust=True, now=NOW, retreat_frequency=bad)
            self.assertEqual(result.point, OperatingPoint(915, 1225))
        timing.derating = {"origin_voltage_mv": 1220}
        result = timing.observe(o, active_mode=True, can_adjust=True, now=NOW+180, retreat_frequency=900)
        self.assertEqual(result.point, OperatingPoint(915, 1220))
        timing.derating = None
        result = timing.observe(o, active_mode=True, can_adjust=True, now=NOW+360, retreat_frequency=900)
        self.assertEqual(result.action, "voltage_probe")
        o.asic_temp_c = 80
        result = timing.observe(o, active_mode=True, can_adjust=True, now=NOW+540, retreat_frequency=900)
        self.assertEqual(result.action, "safety_abort")
        self.assertIsNone(result.point)

    def test_change_is_only_computed_at_the_same_point_and_thermal_band(self):
        for i in range(3):
            self.record(NOW+180*i, median_hashrate_ghs=2000)
            self.record(NOW+180*i+80, v=1205, median_hashrate_ghs=2030)
        for i in range(3):
            self.record(NOW+9*DAY+180*i, median_hashrate_ghs=1980)
        result = self.report(NOW+10*DAY)
        self.assertEqual(result["best"]["change_pct"], -1)
        self.assertIsNone(result["points"][1]["change_pct"])
        self.assertIsNone(self.report(NOW+50*DAY)["best"])

    def test_database_damage_never_disables_protection_or_basic_history(self):
        self.history.db.execute("DROP TABLE silicon_daily")
        self.chip.observe(self.history.db, self.history.context, NOW, sample(1010), eligible=True,
                          qualified=True, failed_gates=(), error_limit=1)
        self.assertIn("unavailable", self.history.status()["warning"])
        self.assertIsNone(self.chip.caution)
        self.assertIsNone(self.history.error)
        self.assertIsInstance(self.history.db, sqlite3.Connection)
        self.assertIsNone(silicon_report(self.history.db, DEVICE, NOW))
