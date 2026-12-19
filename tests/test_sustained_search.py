"""Run the real frequency comparisons with measured-looking, deterministic windows."""

import unittest

import autotune
import config
from capabilities import OutputCurrentPolicy
from hypertune import OperatingPoint, OptimizerPolicy, TrialRole, TunePhase
from safety_governor import LoadGuard, projected_power_w
from tests.test_capabilities import gamma_info
from tests.test_hypertune import controller, observation


def sample(f, v=1200, **changes):
    o = observation(OperatingPoint(f, v), 2.04*f, mad=54, sample_count=36,
                    temp=45, vr_temp=50, power=35)
    o.expected_hashrate_ghs = 2.04*f
    o.window_duration_seconds = 180
    o.accepted_delta = 28
    o.rejected_delta = 0
    o.output_current_a = 23.4
    o.output_current_max_a = 23.6
    o.output_current_slope_a_per_min = 0.01
    o.peak_power_w = 35.4
    o.power_slope_w_per_min = 0.01
    o.domain_min_max_ratio = 0.95
    o.domain_hashrates_ghs = (510.0, 510.0, 510.0, 510.0)
    for key, value in changes.items():
        setattr(o, key, value)
    return o


def tuner(**policy):
    c = controller(coarse=25, output_current_policy=OutputCurrentPolicy(), confirmations=2)
    c.max_power = 40
    c.policy.sustained_search_enabled = True
    c.policy.fan_telemetry_enabled = False
    for key, value in policy.items():
        setattr(c.policy, key, value)
    return c


def tick(c, f, v=1200, *, cap=1100, target=None, **changes):
    return c.observe(sample(f, v, **changes), can_optimize=True,
                     runtime_max_frequency=cap, target_hashrate_cap=target)


class SustainedSearchTests(unittest.TestCase):
    def test_device_opt_in_and_verified_current_required(self):
        field = "hypertune_sustained_search_enabled"
        self.assertFalse(OptimizerPolicy.from_config({}).sustained_search_enabled)
        overrides = config.validate_device_policy_overrides({field: True})
        c = controller()
        c.update_policy(OptimizerPolicy.from_config(overrides))
        self.assertFalse(c.sustained_search)
        self.assertTrue(tuner().sustained_search)
        self.assertFalse(tuner(min_frequency_step_mhz=10).sustained_search)
        self.assertFalse(tuner(voltage_step_mv=10).sustained_search)
        self.assertNotEqual(autotune._metrics_context("010203040506", {}, overrides, OutputCurrentPolicy()),
                            autotune._metrics_context("010203040506", {}, {}, OutputCurrentPolicy()))

    def test_floor_is_approached_with_voltage_first_and_a_new_window_each_time(self):
        c = tuner()
        c.learned_voltage_floors = ((1005, 1210),)
        for voltage in (1200, 1205):
            for attempt in range(2):
                if not attempt:
                    result = tick(c, 1000, voltage)
                self.assertEqual(result.point, OperatingPoint(1000, voltage + 5))
                self.assertEqual(tick(c, 1000, voltage + 5).point, OperatingPoint(1000, voltage))
                result = tick(c, 1000, voltage)
            self.assertTrue(result.details["promoted"])
            self.assertEqual(c.voltage_bridge_origin, OperatingPoint(1000, 1200))
        self.assertEqual(tick(c, 1000, 1210).point, OperatingPoint(1005, 1210))

    def test_no_voltage_preparation_if_destination_is_unreachable(self):
        for kwargs in (dict(cap=1000), dict(target=2040), dict(output_current_max_a=24.6),
                       dict(peak_power_w=39.2), dict(accepted_delta=0)):
            c = tuner()
            c.learned_voltage_floors = ((1005, 1220),)
            self.assertFalse(tick(c, 1000, **kwargs).changed)
            self.assertIsNone(c.challenger)

    def test_noisy_positive_delta_can_repeat_once_and_does_not_count_as_a_win(self):
        c = tuner()
        for attempt in range(2):
            if not attempt:
                tick(c, 1000)
            for f in [1005, 1010, 1015, 1020]:
                tick(c, f)
            tick(c, 1025, median_hashrate_ghs=2050)
            result = tick(c, 1000)
            self.assertEqual(c.pending_wins, 0)
            self.assertEqual(c.champion, OperatingPoint(1000, 1200))
            self.assertTrue(result.changed)
            self.assertEqual(c.comparison_retry, attempt == 0)
            if attempt == 0:
                self.assertEqual(c.sweep.target.frequency_mhz, 1025)
            else:
                self.assertLess(c.sweep.target.frequency_mhz, 1025)

    def test_failed_voltage_recheck_cannot_be_retried_as_noisy_evidence(self):
        c = tuner()
        tick(c, 1000, error_pct=0.6)
        self.assertEqual(c.challenger_kind, "max_voltage")
        tick(c, 1000, 1205, median_hashrate_ghs=2015)
        result = tick(c, 1000, peak_power_w=39.4)
        self.assertFalse(result.changed)
        self.assertFalse(c.comparison_retry)
        self.assertIsNone(c.challenger)

    def test_hold_recheck_can_prepare_a_voltage_floor_and_backoff_is_bounded(self):
        c = tuner()
        c.phase = TunePhase.HOLD
        c.maximum_champion = c.champion
        c.learned_voltage_floors = ((1005, 1210),)
        for _ in range(6):
            result = tick(c, 1000)
        self.assertEqual(result.point, OperatingPoint(1000, 1205))
        self.assertEqual(c.recheck_required, 12)
        c.recheck_misses = 20
        self.assertEqual(c.recheck_required, 24)

    def test_moderate_timing_errors_on_hold_recheck_voltage_never_clock(self):
        c = tuner()
        c.phase = TunePhase.HOLD
        c.maximum_champion = c.champion
        self.assertFalse(tick(c, 1000, error_pct=0.6, output_current_max_a=24.8).changed)
        self.assertEqual(c.recheck_windows, 0)
        for _ in range(5):
            self.assertFalse(tick(c, 1000, error_pct=0.6).changed)
        self.assertEqual(tick(c, 1000, error_pct=0.6).point, OperatingPoint(1000, 1205))
        self.assertEqual(c.challenger_kind, "max_voltage")

    def test_noise_larger_than_one_step_does_not_end_search(self):
        c = tuner()
        # 10.2 GH/s per increment. Each comparison needs more than 16 GH/s.
        ascent = [1000, 1005, 1010, 1015, 1020, 1025]
        for attempt in range(3):
            for f in ascent:
                self.assertEqual(c.champion, OperatingPoint(1000, 1200))
                result = tick(c, f)
                if f < 1025:
                    self.assertEqual(result.point, OperatingPoint(f+5, 1200))
                    self.assertEqual(c.role, TrialRole.CHALLENGER)
                    self.assertEqual(c.sweep.promoting, attempt == 2)
                elif attempt < 2:
                    self.assertEqual(result.point, OperatingPoint(1000, 1200))
                    self.assertEqual(c.role, TrialRole.RETURN)
        self.assertGreater(c.last_comparison["noise_requirement_ghs"], 10.2)
        self.assertTrue(result.details["promoted"])
        self.assertFalse(result.changed)
        self.assertEqual(c.champion, OperatingPoint(1025, 1200))
        self.assertIsNone(c.sweep)
        self.assertEqual(tick(c, 1025).point.frequency_mhz, 1030)

    def test_unsafe_intermediate_never_becomes_champion_or_triggers_voltage(self):
        for failure in (dict(accepted_delta=0), dict(rejected_delta=2), dict(vr_temp_c=90),
                        dict(asic_temp_c=70), dict(min_input_voltage_mv=4500), dict(valid=False),
                        dict(fault_active=True), dict(actual_frequency_mhz=1000), dict(power_w=39),
                        dict(output_current_max_a=25), dict(output_current_max_a=None),
                        dict(output_current_slope_a_per_min=None), dict(domain_min_max_ratio=0.7),
                        dict(domain_hashrates_ghs=(400, 400)), dict(collapsed_domain_indexes=(0,)),
                        dict(peak_power_w=40), dict(peak_power_w=39.5), dict(power_slope_w_per_min=5),
                        dict(p10_hashrate_ghs=1850), dict(mean_hashrate_ghs=1900)):
            with self.subTest(failure=failure):
                c = tuner()
                tick(c, 1000)
                ret = tick(c, 1005, **failure)
                self.assertEqual(ret.point, OperatingPoint(1000, 1200))
                self.assertEqual(c.champion, ret.point)
                self.assertIsNone(c.sweep)
                self.assertTrue(c.voltage_probe_attempted)
                self.assertEqual(c.pending_wins, 0)

    def test_abort_even_on_final_replay_or_runtime_limit_change(self):
        c = tuner()
        for f in [1000, 1005, 1010, 1015, 1020, 1025] * 2 + [1000]:
            tick(c, f)
        self.assertTrue(c.sweep.promoting)
        result = tick(c, 1005, cap=1010)
        self.assertEqual(result.point, OperatingPoint(1000, 1200))
        self.assertIsNone(c.sweep)
        self.assertEqual(c.pending_wins, 0)

    def test_tighter_regulator_limit_still_requires_a_settled_retry(self):
        c = tuner(max_vr_temperature_slope_c_per_min=0.1)
        tick(c, 1000)
        self.assertFalse(tick(c, 1005, vr_temp_slope_c_per_min=0.5).changed)
        self.assertEqual(tick(c, 1005).point.frequency_mhz, 1010)
        self.assertFalse(tick(c, 1010, vr_temp_slope_c_per_min=0.5).changed)
        self.assertEqual(tick(c, 1010, vr_temp_slope_c_per_min=0.5).point, c.champion)

    def test_cool_regulator_ticks_do_not_delay_sweep_but_rejects_still_stop_it(self):
        c = tuner()
        c.max_temperature, c.max_vr_temperature = 65, 89
        tick(c, 1000)
        for f in (1005, 1010):
            self.assertEqual(tick(c, f, vr_temp_slope_c_per_min=0.5).point.frequency_mhz, f + 5)
        self.assertEqual(tick(c, 1015, vr_temp_c=46.6111, vr_temp_slope_c_per_min=0.311664,
                              rejected_delta=1).point, c.champion)
        self.assertIsNone(c.sweep)

    def test_replay_winter_hold_preserves_clean_windows(self):
        c = tuner()
        c.max_temperature, c.max_vr_temperature = 65, 89
        c.phase, c.maximum_champion = TunePhase.HOLD, c.champion
        c.recheck_misses = 2
        for _ in range(5):
            tick(c, 1000)
        # These consecutive three-minute windows used to reset the recheck at 5/24.
        for a, v, da, dv in [(42.09722, 44.61111, 0.422407, 0.470943),
                             (42.85764, 45.80556, 0.102169, 0.307150)]:
            tick(c, 1000, asic_temp_c=a, vr_temp_c=v, asic_temp_slope_c_per_min=da,
                 vr_temp_slope_c_per_min=dv)
        self.assertEqual((c.recheck_windows, c.recheck_required), (7, 24))
        for _ in range(16):
            self.assertFalse(tick(c, 1000).changed)
        self.assertEqual(tick(c, 1000, vr_temp_slope_c_per_min=0.294).point.frequency_mhz, 1005)

    def test_challenger_error_returns_to_baseline_before_voltage_probe(self):
        c = tuner()
        tick(c, 1000)
        ret = tick(c, 1005, error_pct=0.6)
        self.assertEqual(ret.point, OperatingPoint(1000, 1200))
        trial = tick(c, 1000)
        self.assertEqual(trial.point, OperatingPoint(1000, 1205))
        self.assertEqual(c.challenger_kind, "max_voltage")
        self.assertEqual(c.champion, OperatingPoint(1000, 1200))

    def test_peak_forecast_and_voltage_floors_bound_the_whole_route(self):
        for edits in (dict(output_current_max_a=24.75), dict(peak_power_w=39.6)):
            c = tuner()
            result = tick(c, 1000, **edits)
            self.assertFalse(result.changed)
            self.assertIsNone(c.sweep)
        c = tuner()
        c.learned_voltage_floors = ((1015, 1205),)
        tick(c, 1000)
        self.assertEqual(c.sweep.target.frequency_mhz, 1010)
        for cap, target in ((1012, None), (1100, 2061)):
            c = tuner()
            tick(c, 1000, cap=cap, target=target)
            self.assertEqual(c.sweep.target.frequency_mhz, 1010)

    def test_hold_retries_without_weather_change_and_backs_off_after_miss(self):
        c = tuner()
        c.phase = TunePhase.HOLD
        c.maximum_champion = c.champion
        for _ in range(5):
            self.assertFalse(tick(c, 1000).changed)
        self.assertFalse(tick(c, 1000, output_current_max_a=24.8).changed)
        self.assertEqual(c.recheck_windows, 0)
        for _ in range(6):
            outcome = tick(c, 1000)
        self.assertEqual(outcome.point, OperatingPoint(1005, 1200))
        self.assertEqual(c.challenger_kind, "headroom_frequency")
        for f in (1005, 1010, 1015, 1020, 1025):
            tick(c, f, median_hashrate_ghs=2040)
        tick(c, 1000)
        self.assertEqual(c.recheck_required, 12)
        self.assertEqual(c.champion, OperatingPoint(1000, 1200))

    def test_efficiency_cannot_walk_clock_down_or_use_raw_noise_as_budget(self):
        c = tuner()
        c.phase = TunePhase.MAX_CONFIRM
        for _ in range(2):
            tick(c, 1000, hashrate_mad_ghs=95)
        self.assertAlmostEqual(c.hashrate_floor_ghs, 2040 * 0.995)
        c.efficiency_voltage_exhausted = True
        self.assertFalse(tick(c, 1000).changed)
        self.assertEqual(c.phase, TunePhase.EFFICIENCY_CONFIRM)


class PowerTests(unittest.TestCase):
    def test_last_readback_blocks_compound_and_oversized_steps(self):
        live = gamma_info(frequency=1000, actualFrequency=1000, coreVoltage=1200,
                          coreVoltageActual=1192, power=34, current=22000, vrTemp=49)
        for f, v in ((1005, 1205), (1010, 1200), (1000, 1210), (995, 1205), (1005, 1195)):
            self.assertIn("single", autotune._upward_write_denial(live, v, f, safety_limits={"staged_step": True}))
        for f, v in ((1005, 1200), (1000, 1205), (525, 1150)):
            self.assertIsNone(autotune._upward_write_denial(live, v, f, safety_limits={"staged_step": True}))

    def test_projected_peak_and_drift_block_an_increase_but_never_a_reduction(self):
        limits = dict(power_budget_w=40, hard_max_watts=42, window_peak_w=39.3, power_slope=0.2)
        self.assertGreater(projected_power_w(39.3, 1000, 1200, 1005, 1200, 0.2), 40)
        live = gamma_info(frequency=1000, actualFrequency=1000, coreVoltage=1200,
                          coreVoltageActual=1192, power=35, current=23000, vrTemp=49)
        for f, v in ((1005, 1200), (1000, 1205)):
            self.assertIn("power", autotune._upward_write_denial(live, v, f, safety_limits=limits))
        self.assertIsNone(autotune._upward_write_denial(dict(live, power=45), 1150, 525, safety_limits=limits))
        self.assertIsNone(autotune._upward_write_denial(live, 1200, 1005, safety_limits=dict(limits, window_peak_w=35)))

    def test_pressure_at_budget_reduces_load_after_three_polls(self):
        guard = LoadGuard()
        def poll(t, watts):
            return guard.sample(t, current=None, temp=43, vr_temp=50, max_temp=65,
                                max_vr_temp=89, power=watts, power_budget=40)
        for t, w in enumerate((40, 40, 39.9, 40.1, 40)):
            self.assertIsNone(poll(t*5, w))
        self.assertIn("power", poll(25, 40))


if __name__ == "__main__":
    unittest.main()
