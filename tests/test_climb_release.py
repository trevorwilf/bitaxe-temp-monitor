"""An ordinary climb must not end below the tuning range because of a passing condition."""
import unittest
from dataclasses import replace

import autotune
from hypertune import OperatingPoint, TrialRole, TunePhase
from safety_governor import temperature_trend
from tests.test_sustained_search import sample, tuner
from tests.test_timing_margin import BASE_TIME, controller as timing_controller

BLOCKED = OperatingPoint(940, 1175)
STOPPED = OperatingPoint(935, 1175)


class RegulatorStepTests(unittest.TestCase):
    """The Gamma 601 reports its regulator temperature in whole degrees."""

    def trend(self, *, temp=29, peak=30, rise=1, slope=1.24, tail=1.24, ceiling=89, sensor="vr", settling=True):
        o = replace(sample(825, 1185), vr_temp_c=temp, peak_vr_temp_c=peak, vr_temp_range_c=rise,
                    vr_temp_slope_c_per_min=slope, vr_tail_slope_c_per_min=tail,
                    asic_temp_c=temp, peak_asic_temp_c=peak,
                    asic_temp_slope_c_per_min=slope, asic_tail_slope_c_per_min=tail,
                    window_duration_seconds=60, thermal_horizon_seconds=180)
        return temperature_trend(o, sensor, ceiling, timing_controller().policy, pressure=False,
                                 settling=settling)

    def test_december_18_replay_keeps_the_voltage_trial(self):
        """At 825 MHz one step from 29 to 30 C undid a voltage trial and cut the clock."""
        margin = timing_controller()
        for last, passes in ((30, True), (31, False)):
            with self.subTest(last=last):
                rows = [dict(ts=5 * i, temp=37, asic_temp=37, vr_temp=t, power=23.8, hash_rate=1680)
                        for i, t in enumerate([29] * 8 + [last] * 3)]
                o = autotune._build_tuning_observation(autotune._summarize_observation(rows), 825, 1185)
                self.assertGreater(o.vr_temp_slope_c_per_min, 1)
                self.assertEqual(o.vr_temp_range_c, last - 29)
                failed = margin.voltage_safety(o, 1185, settling=True)["failed_gates"]
                self.assertEqual(not any("VR settling" in g or "VR temperature" in g for g in failed), passes)

    def test_more_than_one_step_is_still_a_runaway(self):
        self.assertFalse(self.trend(rise=2).passed)
        self.assertFalse(self.trend(rise=None).passed)

    def test_a_step_near_the_ceiling_is_still_a_runaway(self):
        self.assertFalse(self.trend(temp=79, peak=80).passed)
        self.assertTrue(self.trend(temp=78, peak=79).passed)

    def test_projected_overheating_is_still_blocked(self):
        self.assertFalse(self.trend(temp=78, peak=79, slope=4, tail=4).passed)

    def test_chip_temperature_and_missing_readings_get_no_allowance(self):
        self.assertFalse(self.trend(sensor="asic", ceiling=65).passed)
        self.assertFalse(self.trend(slope=None).passed)


class ReopenTests(unittest.TestCase):
    def stopped(self):
        """Two failures at 940 MHz, then the ordinary handoff at 935 MHz."""
        live = sample(935, 1175)
        margin = timing_controller()
        margin._reject(BLOCKED, live, "first", BASE_TIME)
        margin._reject(BLOCKED, live, "second", BASE_TIME)
        self.assertIsNotNone(margin.lock_bridge_frontier(STOPPED, BLOCKED, live, "second", now=BASE_TIME))
        c = tuner()
        c.adopt_reachable_frontier(live, blocked_candidate=BLOCKED, reason="second", failure_count=2)
        c.phase, c.role = TunePhase.HOLD, TrialRole.CHAMPION
        return c, margin, live

    def test_climb_resumes_only_after_the_cooldown(self):
        c, margin, live = self.stopped()
        until = margin.rejected_pairs["940:1175"]["cooldown_until_epoch"]
        self.assertFalse(autotune._reopen_bridge_frontier(c, margin, live, 1000, until - 1))
        self.assertEqual(c.phase, TunePhase.HOLD)
        self.assertIsNotNone(margin.bridge_frontier)
        self.assertTrue(autotune._reopen_bridge_frontier(c, margin, live, 1000, until + 1))
        self.assertEqual((c.phase, c.champion, c.frontier_adoption), (TunePhase.BASELINE, STOPPED, None))
        self.assertIsNone(margin.active_bridge_frontier(live))
        self.assertTrue(margin.review_candidate(live, BLOCKED, now=until + 1)["allowed"])

    def test_another_failure_locks_it_for_longer(self):
        c, margin, live = self.stopped()
        first = dict(margin.rejected_pairs["940:1175"])
        now = first["cooldown_until_epoch"] + 1
        self.assertTrue(autotune._reopen_bridge_frontier(c, margin, live, 1000, now))
        margin._reject(BLOCKED, live, "third", now)
        again = margin.rejected_pairs["940:1175"]
        self.assertEqual(again["failures"], 3)
        self.assertGreater(again["cooldown_seconds"], first["cooldown_seconds"])
        self.assertIsNotNone(margin.lock_bridge_frontier(STOPPED, BLOCKED, live, "third", now=now))
        self.assertFalse(margin.release_bridge_frontier(live, BLOCKED, now=now + 1))

    def test_other_states_are_left_alone(self):
        later = BASE_TIME + 30 * 86400
        for change in ("in range", "confirming", "trial", "not adopted", "soak policy"):
            with self.subTest(change):
                c, margin, live = self.stopped()
                floor = 1000
                if change == "in range":
                    floor = 935
                elif change == "confirming":
                    c.phase = TunePhase.MAX_CONFIRM
                elif change == "trial":
                    c.role = TrialRole.CHALLENGER
                elif change == "not adopted":
                    c.frontier_adoption = None
                else:
                    c.policy.sustained_search_enabled = False
                self.assertFalse(autotune._reopen_bridge_frontier(c, margin, live, floor, later))
                self.assertIsNotNone(margin.bridge_frontier)


if __name__ == "__main__":
    unittest.main()
