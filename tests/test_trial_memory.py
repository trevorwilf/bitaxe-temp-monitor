"""A repeated miss can change the order of experiments, never their outcome."""

import unittest
from unittest.mock import patch

from hypertune import OperatingPoint, TunePhase
from tests.test_sustained_search import tick, tuner


class TrialMemoryTests(unittest.TestCase):
    def recheck(self, c, **changes):
        c.phase, c.maximum_champion = TunePhase.HOLD, c.champion
        for _ in range(c.recheck_required):
            decision = tick(c, 1000, **changes)
        return decision

    def stops(self, c, count=2, first=False, **changes):
        for _ in range(count):
            self.assertEqual(self.recheck(c).point, OperatingPoint(1005, 1200))
            if not first:
                tick(c, 1005)
            self.assertEqual(tick(c, 1005 if first else 1010, error_pct=.7, **changes).point,
                             c.champion)

    def test_two_stops_allow_only_a_fresh_voltage_comparison(self):
        c = tuner()
        self.stops(c)
        d = self.recheck(c, error_pct=.15)
        self.assertIn("two timing stops", d.reason)
        self.assertEqual(d.point, OperatingPoint(1000, 1205))
        self.assertFalse(c._trial_misses)
        self.assertEqual(c.pending_wins, 0)
        self.assertEqual(tick(c, 1000, 1205).point, c.champion)
        self.assertEqual(c.champion.voltage_mv, 1200)
        self.assertIsNone(c.voltage_bridge_origin)
        self.assertTrue(tick(c, 1000).details["promoted"])
        # Still provisional: the origin is kept until a faster clock wins.
        self.assertEqual(c.voltage_bridge_origin, OperatingPoint(1000, 1200))
        self.assertEqual(c.learned_voltage_floors, ())

    def test_old_timing_evidence_is_insufficient_and_new_attempt_is_one_shot(self):
        c = tuner()
        self.stops(c)
        self.assertEqual(self.recheck(c).point, OperatingPoint(1005, 1200))
        self.assertEqual(c.sweep.target.frequency_mhz, 1005)
        self.assertFalse(c._trial_misses)
        tick(c, 1005)
        tick(c, 1000)
        self.assertNotEqual(c.champion.voltage_mv, 1205)

    def test_voltage_limit_and_first_step_stop_leave_baseline_alone(self):
        c = tuner()
        self.stops(c, first=True)
        c.max_voltage = 1200
        self.assertFalse(self.recheck(c, error_pct=.15).changed)
        self.assertEqual(c.phase, TunePhase.HOLD)
        self.assertEqual(c.recheck_windows, 0)
        self.assertEqual(self.recheck(c).point, OperatingPoint(1005, 1200))
        self.assertEqual(c.sweep.target.frequency_mhz, 1025)

    def test_maximize_respects_runtime_cap_and_voltage_guard(self):
        c = tuner()
        self.stops(c)
        c._reset_frequency_frontier()
        d = tick(c, 1000, cap=1005, error_pct=.15)
        self.assertEqual(d.point, OperatingPoint(1005, 1200))
        self.assertEqual(len(c._trial_misses), 2)
        c = tuner()
        self.stops(c)
        c._reset_frequency_frontier()
        with patch.object(c, "_voltage_step_safe", return_value=(False, "insufficient room")):
            d = tick(c, 1000, error_pct=.15)
        self.assertEqual(d.point, OperatingPoint(1005, 1200))
        self.assertEqual(c.sweep.target.frequency_mhz, 1005)

    def test_temperature_change_clean_pass_expiry_and_reset(self):
        for changes in (dict(asic_temp_c=41), dict(vr_temp_c=44)):
            c = tuner()
            self.stops(c)
            self.recheck(c, **changes)
            self.assertEqual(c.sweep.target.frequency_mhz, 1025)
            tick(c, 1005)
            tick(c, 1010)
            self.assertFalse(c._trial_misses)
        c = tuner()
        with patch("hypertune.time.monotonic", return_value=100):
            self.stops(c)
        with patch("hypertune.time.monotonic", return_value=100 + 6 * 3600):
            self.recheck(c)
        self.assertFalse(c._trial_misses)
        self.assertEqual(c.sweep.target.frequency_mhz, 1025)
        c = tuner()
        self.stops(c)
        self.assertFalse(tuner()._trial_misses)
        c.reset(c.champion, "recovery")
        self.assertFalse(c._trial_misses)

    def test_missing_work_and_faults_never_form_timing_evidence(self):
        for changes in (dict(accepted_delta=0), dict(fault_active=True),
                        dict(domain_hashrates_ghs=()), dict(rejected_delta=1),
                        dict(mean_hashrate_ghs=1700)):
            c = tuner()
            self.stops(c, count=1, first=True, **changes)
            self.assertFalse(c._trial_misses)

    def test_undervolt_skip_still_requires_full_confirmation(self):
        c = tuner()
        c.maximum_champion, c.hashrate_floor_ghs = c.champion, 2000
        for attempt in range(4):
            c.phase = TunePhase.EFFICIENCY
            c.efficiency_voltage_exhausted = False
            d = tick(c, 1000)
            if attempt == 2:
                self.assertFalse(d.changed)
                self.assertIn("two error regressions", d.reason)
                self.assertEqual(c.phase, TunePhase.EFFICIENCY_CONFIRM)
                self.assertEqual(c.confirm_windows, 0)
                self.assertEqual(c.confirmation_required_windows, c.policy.qualification_windows)
                continue
            self.assertEqual(d.point, OperatingPoint(1000, 1195))
            tick(c, 1000, 1195, error_pct=.25, power_w=34)
            tick(c, 1000)

    def test_efficiency_power_loss_alone_does_not_skip_a_voltage(self):
        c = tuner()
        c.maximum_champion, c.hashrate_floor_ghs = c.champion, 2000
        for _ in range(3):
            c.phase = TunePhase.EFFICIENCY
            c.efficiency_voltage_exhausted = False
            self.assertEqual(tick(c, 1000).point, OperatingPoint(1000, 1195))
            tick(c, 1000, 1195, power_w=35.2)
            tick(c, 1000)
            self.assertFalse(c._trial_misses)
