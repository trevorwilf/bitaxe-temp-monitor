"""Run the real frequency comparisons with measured-looking, deterministic windows."""

import unittest
from dataclasses import replace

import autotune
import config
from capabilities import OutputCurrentPolicy
from hypertune import OperatingPoint, OptimizerPolicy, ShareCounters, TrialRole, TunePhase
from recovery import CrashSignal, RecoveryPolicy, RecoveryTracker
from safety_governor import LoadGuard, PRESSURE_FRACTION, PROBE_FRACTION, power_fractions, projected_power_w
from timing_margin import TimingMarginPolicy
from tests.test_capabilities import gamma_info
from tests.test_hypertune import controller, observation
from tests.test_timing_margin import controller as timing_controller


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


class RecoveryProbeTests(unittest.TestCase):
    def test_adjacent_cap_gets_real_windows_then_a_fresh_comparison(self):
        for temperature, required in ((25, 3), (10, 6)):
            with self.subTest(required=required):
                c = tuner()
                baseline = c.champion
                origin = OperatingPoint(1000, 1195)
                c.voltage_bridge_origin = origin
                c.frequency_gain_after_bridge = False
                tracker = RecoveryTracker(
                    RecoveryPolicy(policy_mode="adaptive", cooldown_seconds=60,
                                   derate_step_mhz=50, probation_healthy_windows=3),
                    1100, 525, 1150, now=0,
                )
                tracker.record_crash(CrashSignal("power_fault", "trip"), 1055, 1240, {},
                                     environment={"temperature_c": 25}, now=0)
                tracker.refresh(180)
                self.assertEqual(tracker.runtime_max_frequency, 1005)
                probe = tick(c, 1000, cap=1005, share_counts=ShareCounters(28, 0, 0), stale_delta=0).point
                self.assertEqual(probe, OperatingPoint(1005, 1200))
                for n in range(1, required + 1):
                    now = 180 * (n + 1)
                    o = sample(1005, share_counts=ShareCounters(28 * (n + 1), 0, 0), stale_delta=0)
                    tracker.note_qualified_window(1005, 1200, eligible=c.preflight(o)["eligible"],
                                                  environment={"temperature_c": temperature}, now=now)
                    remaining = tracker.probation_windows_remaining(1005, 1200, now=now)
                    self.assertEqual(remaining, required - n)
                    result = c.observe(o, can_optimize=tracker.can_optimize(now),
                                       runtime_max_frequency=tracker.runtime_max_frequency,
                                       probation_remaining=remaining)
                    self.assertEqual(c.champion, baseline)
                    self.assertEqual(c.voltage_bridge_origin, origin)
                    self.assertEqual(c.pending_wins, 0)
                    self.assertIsNone(c.last_comparison)
                    if n < required:
                        self.assertIsNone(result.point)
                        self.assertEqual(c.role, TrialRole.CHALLENGER)
                        self.assertEqual(tracker.runtime_max_frequency, 1005)
                        self.assertEqual(tracker.failed_profiles[0]["healthy_windows"], n)
                self.assertEqual(tracker.runtime_max_frequency, 1010)
                self.assertEqual(tracker.crash_count, 1)
                self.assertEqual(result.point, baseline)
                self.assertIsNone(c.sweep)
                self.assertIsNone(c.reference_before)
                self.assertIsNone(c.challenger_observation)
                self.assertEqual(tick(c, 1000, cap=1010).point, probe)
                self.assertEqual(tick(c, 1005, cap=1010).point, baseline)
                self.assertEqual(c.role, TrialRole.RETURN)

    def test_probation_stops_on_pressure_reject_missing_work_or_stalled_progress(self):
        for remaining, changes in ((1, dict(peak_power_w=39.95)), (1, dict(error_pct=0.4)),
                                   (1, dict(rejected_delta=1, stale_delta=1)), (1, dict(accepted_delta=0)),
                                   (1, dict(output_current_max_a=None)), (1, dict(sample_count=10)),
                                   (1, dict(share_counts=None)), (1, dict(share_counts=ShareCounters(28, 0, 0))),
                                   (2, {}), (0, {})):
            with self.subTest(remaining=remaining, changes=changes):
                c = tuner()
                tick(c, 1000, cap=1005, share_counts=ShareCounters(28, 0, 0), stale_delta=0)
                first = sample(1005, share_counts=ShareCounters(56, 0, 0), stale_delta=0)
                self.assertFalse(c.observe(first, can_optimize=True, runtime_max_frequency=1005,
                                           probation_remaining=2).changed)
                values = dict(share_counts=ShareCounters(84, 0, 0), stale_delta=0)
                values.update(changes)
                o = sample(1005, **values)
                self.assertEqual(c.probation_window_ready(o), not changes)
                d = c.observe(o, can_optimize=True, runtime_max_frequency=1005,
                              probation_remaining=remaining)
                self.assertEqual(d.point, OperatingPoint(1000, 1200))
                self.assertIsNone(c.sweep)
                self.assertEqual(c.pending_wins, 0)
                self.assertIsNone(c.challenger_observation)

    def test_no_extra_windows_for_ordinary_probes_or_other_constraints(self):
        for cap, remaining, flag in ((1005, 0, None), (1010, 2, None), (1005, 2, "maintenance"),
                                     (1005, 2, "chip_caution"), (1005, 2, "pending_wins")):
            with self.subTest(cap=cap, remaining=remaining, flag=flag):
                c = tuner()
                tick(c, 1000, cap=1005, share_counts=ShareCounters(28, 0, 0), stale_delta=0)
                if flag:
                    setattr(c, flag, True)
                probe = sample(1005, share_counts=ShareCounters(56, 0, 0), stale_delta=0)
                d = c.observe(probe, can_optimize=True, runtime_max_frequency=cap,
                              probation_remaining=remaining)
                self.assertEqual(d.point, c.champion)
                self.assertEqual(c.role, TrialRole.RETURN)
                self.assertIsNotNone(c.challenger_observation)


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
            self.assertEqual(tick(c, 1000, voltage).point, OperatingPoint(1000, voltage + 5))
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
        self.assertFalse(tick(c, 1000, error_pct=0.6).changed)
        # Three windows settle it. The hold does not wait for its next clock check.
        self.assertEqual(tick(c, 1000, error_pct=0.6).point, OperatingPoint(1000, 1205))
        self.assertEqual((c.champion, c.role), (OperatingPoint(1000, 1205), TrialRole.CHAMPION))

    def test_reduced_headroom_on_return_retests_a_shorter_clock_from_scratch(self):
        c = tuner()
        for f in list(range(1000, 1026, 5)) * 2:
            tick(c, f)
        self.assertEqual(c.pending_wins, 1)
        d = tick(c, 1000, power_w=37.4, peak_power_w=38.7)
        self.assertFalse(d.changed)
        self.assertEqual(c.pending_retest, OperatingPoint(1020, 1200))
        self.assertFalse(c.pending_wins)
        self.assertEqual(tick(c, 1000).point, OperatingPoint(1005, 1200))
        self.assertEqual(c.sweep.target, OperatingPoint(1020, 1200))
        self.assertFalse(c.sweep.promoting)
        self.assertEqual(tick(c, 1005, output_current_max_a=26).point, c.champion)
        self.assertIsNone(c.sweep)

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

    def test_failed_1045_verification_retests_1040_without_inheriting_wins(self):
        c = tuner()
        base = OperatingPoint(1020, 1285)
        c.reset(base, "voltage trial completed")
        c.voltage_bridge_origin = OperatingPoint(1020, 1275)
        c.down_exhausted = True
        for _ in range(2):
            for f in range(1020, 1046, 5):
                tick(c, f, 1285)
        for f in range(1020, 1045, 5):
            tick(c, f, 1285)
        self.assertTrue(c.sweep.promoting)
        self.assertEqual(c.pending_wins, 2)
        decision = tick(c, 1045, 1285, rejected_delta=1, error_pct=0.5247)
        self.assertEqual(decision.point, base)
        self.assertIn("one rejected share", decision.reason)
        self.assertEqual(c.status()["sustained_search"]["retest_mhz"], 1040)
        self.assertEqual(c.role, TrialRole.RETURN)
        self.assertEqual(c.pending_wins, 0)
        self.assertIsNone(c.pending_candidate)
        self.assertFalse(c.paired_deltas)
        self.assertIsNone(c.sweep)
        for attempt in range(3):
            for f in range(1020, 1045, 5):
                self.assertEqual(c.champion, base)
                decision = tick(c, f, 1285)
                if f < 1040:
                    self.assertEqual(decision.point, OperatingPoint(f + 5, 1285))
                    self.assertEqual(c.sweep.target, OperatingPoint(1040, 1285))
                    self.assertEqual(c.sweep.promoting, attempt == 2)
                elif attempt < 2:
                    self.assertEqual(decision.point, base)
        self.assertTrue(decision.details["promoted"])
        self.assertEqual(c.champion, OperatingPoint(1040, 1285))
        self.assertIsNone(c.voltage_bridge_origin)
        self.assertEqual(tick(c, 1040, 1285).point, OperatingPoint(1045, 1285))

    def test_errors_after_a_long_clean_climb_retest_the_last_clean_step(self):
        """December 27, 08:28: 1125 MHz erred and a clean 1120 MHz was forgotten."""
        c = tuner()
        for f in (1000, 1005, 1010, 1015):
            tick(c, f)
        self.assertEqual(tick(c, 1020, error_pct=0.6).point, OperatingPoint(1000, 1200))
        self.assertEqual(c.pending_retest, OperatingPoint(1015, 1200))
        self.assertEqual(c.pending_wins, 0)
        self.assertEqual(tick(c, 1000).point, OperatingPoint(1005, 1200))
        self.assertEqual(c.sweep.target, OperatingPoint(1015, 1200))
        # Errors on the shorter climb keep the ordinary voltage diagnosis.
        self.assertEqual(tick(c, 1005, error_pct=0.6).point, OperatingPoint(1000, 1200))
        self.assertIsNone(c.pending_retest)
        self.assertEqual(tick(c, 1000).point, OperatingPoint(1000, 1205))

    def test_a_clean_step_that_lost_hashrate_is_not_retested(self):
        c = tuner()
        for f in (1000, 1005, 1010):
            tick(c, f)
        tick(c, 1015, median_hashrate_ghs=2005, mean_hashrate_ghs=2005)
        self.assertEqual(tick(c, 1020, error_pct=0.6).point, OperatingPoint(1000, 1200))
        self.assertIsNone(c.pending_retest)

    def test_a_climb_that_runs_out_of_headroom_judges_the_step_it_reached(self):
        """December 27, 06:34: 1120 MHz ran cleanly, 1125 did not fit, and the climb started over."""
        c = tuner()
        for f in (1000, 1005, 1010):
            tick(c, f)
        decision = tick(c, 1015, output_current_max_a=24.7)
        self.assertEqual((decision.point, c.role), (OperatingPoint(1000, 1200), TrialRole.RETURN))
        self.assertEqual(c.challenger, OperatingPoint(1015, 1200))
        self.assertIn(("sweep_shortened", OperatingPoint(1015, 1200), {"wanted_mhz": 1025}), c.audit)
        tick(c, 1000)
        self.assertEqual(c.last_comparison["candidate_hashrate_ghs"], 2.04 * 1015)
        self.assertEqual(c.champion, OperatingPoint(1000, 1200))

    def test_a_climb_judges_the_last_step_that_errors_allow(self):
        """December 28, 03:22: 1115 MHz ran at 0.41%, 1120 failed at 0.86%, and 1115 was forgotten."""
        for error, stops in ((0.34, False), (0.36, True), (0.49, True)):
            with self.subTest(error):
                c = tuner()
                tick(c, 1000)
                decision = tick(c, 1005, error_pct=error)
                self.assertEqual(decision.point, OperatingPoint(1000 if stops else 1010, 1200))
                if stops:
                    self.assertEqual((c.role, c.challenger), (TrialRole.RETURN, OperatingPoint(1005, 1200)))
                    self.assertEqual(c.audit[-1][0], "sweep_shortened")
                    tick(c, 1000)
                    self.assertEqual(c.last_comparison["candidate_hashrate_ghs"], 2.04 * 1005)

    def test_a_baseline_with_such_errors_tries_voltage_instead_of_the_clock(self):
        for error, point in ((0.34, OperatingPoint(1005, 1200)), (0.36, OperatingPoint(1000, 1205))):
            with self.subTest(error):
                self.assertEqual(tick(tuner(), 1000, error_pct=error).point, point)

    def test_the_other_tuners_keep_half_the_limit(self):
        self.assertEqual(tuner(sustained_search_enabled=False)._clock_error_limit, 0.5)
        self.assertEqual(tuner()._clock_error_limit, 0.35)

    def test_a_step_that_could_not_keep_its_load_still_starts_over(self):
        for load in (dict(output_current_max_a=24.9), dict(peak_power_w=39.8), dict(power_slope_w_per_min=5)):
            with self.subTest(load):
                c = tuner()
                for f in (1000, 1005, 1010):
                    tick(c, f)
                self.assertEqual(tick(c, 1015, **load).point, OperatingPoint(1000, 1200))
                self.assertIsNone(c.challenger_observation)
                self.assertEqual(c.role, TrialRole.CHAMPION)

    def test_clean_shares_with_elevated_errors_keep_the_voltage_diagnosis(self):
        c = tuner()
        for f in (1000, 1005):
            tick(c, f)
        self.assertEqual(tick(c, 1010, error_pct=0.6).point, c.champion)
        self.assertIsNone(c.pending_retest)
        self.assertEqual(tick(c, 1000).point, OperatingPoint(1000, 1205))
        self.assertEqual(c.challenger_kind, "max_voltage")

    def bridge_ascent(self, stop=1085):
        c = tuner()
        c.reset(OperatingPoint(1065, 1295), "qualified voltage bridge")
        c.voltage_bridge_origin = OperatingPoint(1065, 1290)
        c.down_exhausted = True
        for f in range(1065, stop, 5):
            self.assertEqual(tick(c, f, 1295).point, OperatingPoint(f + 5, 1295))
        return c

    def test_timing_stop_on_bridge_requires_fresh_pairs_and_final_ascent(self):
        c = self.bridge_ascent()
        base, target = c.champion, OperatingPoint(1080, 1295)
        stop = tick(c, 1085, 1295, error_pct=0.646)
        self.assertEqual(stop.point, base)
        self.assertEqual(c.pending_retest, target)
        self.assertIn("0.646%", stop.reason)
        self.assertIsNone(c.reference_before)
        self.assertEqual(c.pending_wins, 0)
        for attempt in range(3):
            for f in range(1065, 1081, 5):
                self.assertEqual(c.champion, base)
                d = tick(c, f, 1295)
                if f < 1080:
                    self.assertEqual(d.point, OperatingPoint(f + 5, 1295))
                    self.assertEqual(c.sweep.target, target)
                    self.assertEqual(c.sweep.promoting, attempt == 2)
                elif attempt < 2:
                    self.assertEqual(d.point, base)
        self.assertTrue(d.details["promoted"])
        self.assertEqual(c.champion, target)
        self.assertIsNone(c.shorter_target)
        self.assertIsNone(c.voltage_bridge_origin)

    def test_timing_retest_is_bounded_and_skips_short_or_weak_routes(self):
        c = self.bridge_ascent(1090)
        tick(c, 1090, 1295, error_pct=0.947)
        self.assertEqual(c.pending_retest, OperatingPoint(1085, 1295))
        for f in range(1065, 1085, 5):
            tick(c, f, 1295)
        self.assertEqual(tick(c, 1085, 1295, error_pct=0.552).point, c.champion)
        self.assertIsNone(c.pending_retest)
        self.assertIsNone(c.shorter_target)
        self.assertEqual(c.last_frequency_rejection.point, OperatingPoint(1085, 1295))
        for stop, changes in ((1080, {}), (1085, dict(error_pct=1.01)),
                              (1085, dict(accepted_delta=0)), (1085, dict(rejected_delta=2)),
                              (1085, dict(peak_power_w=40)), (1085, dict(output_current_max_a=25)),
                              (1085, dict(p10_hashrate_ghs=1750)), (1085, dict(mean_hashrate_ghs=1900)),
                              (1085, dict(fault_active=True)), (1085, dict(asic_telemetry_complete=False))):
            with self.subTest(stop=stop, changes=changes):
                c = self.bridge_ascent(stop)
                self.assertEqual(tick(c, stop, 1295, **{"error_pct": 0.6, **changes}).point,
                                 c.champion)
                self.assertIsNone(c.pending_retest)

    def test_timing_retest_checks_work_at_the_proposed_clock(self):
        # All steps are within the ascent guards. Only the last clean
        # step regresses beyond the 16.7 GH/s measurement noise.
        for weak in (dict(mean_hashrate_ghs=2135, median_hashrate_ghs=2135, p10_hashrate_ghs=2100),
                     dict(mean_hashrate_ghs=2155), dict(median_hashrate_ghs=2155),
                     dict(p10_hashrate_ghs=2153)):
            with self.subTest(weak=weak):
                c = self.bridge_ascent(1080)
                self.assertEqual(tick(c, 1080, 1295, **weak).point, OperatingPoint(1085, 1295))
                self.assertEqual(tick(c, 1085, 1295, error_pct=0.65).point, c.champion)
                self.assertIsNone(c.pending_retest)
                self.assertIsNone(c.shorter_target)
                self.assertEqual(c.last_frequency_rejection.point, OperatingPoint(1085, 1295))

    def test_timing_retest_tolerates_noise_but_never_credits_the_intermediate_step(self):
        c = self.bridge_ascent(1080)
        tick(c, 1080, 1295, mean_hashrate_ghs=2156, median_hashrate_ghs=2156,
             p10_hashrate_ghs=2154)
        tick(c, 1085, 1295, error_pct=0.65)
        self.assertEqual(c.pending_retest, OperatingPoint(1080, 1295))
        self.assertEqual(tick(c, 1065, 1295).point, OperatingPoint(1070, 1295))
        self.assertEqual(c.pending_wins, 0)
        self.assertIsNone(c.challenger_observation)

    def test_timing_retest_rechecks_limits_and_preserves_rollback(self):
        for change in (dict(cap=1075), dict(target=2190), dict(error_pct=0.51),
                       dict(rejected_delta=1), dict(accepted_delta=0), dict(peak_power_w=40)):
            with self.subTest(change=change):
                c = self.bridge_ascent()
                tick(c, 1085, 1295, error_pct=0.51)
                self.assertIsNotNone(c.pending_retest)
                self.assertFalse(tick(c, 1065, 1295, **change).changed)
                self.assertIsNone(c.sweep)
                self.assertIsNone(c.pending_retest)
                self.assertIsNone(c.shorter_target)
                self.assertEqual(c.interrupt_search("guard"), OperatingPoint(1065, 1290))

    def test_unproductive_timing_retest_returns_to_original_voltage(self):
        c = self.bridge_ascent()
        tick(c, 1085, 1295, error_pct=0.646)
        for f in (1065, 1070, 1075):
            self.assertEqual(tick(c, f, 1295).point, OperatingPoint(f + 5, 1295))
        result = tick(c, 1080, 1295, median_hashrate_ghs=2160, mean_hashrate_ghs=2160,
                      p10_hashrate_ghs=2158)
        self.assertEqual(result.point, OperatingPoint(1065, 1295))
        rollback = tick(c, 1065, 1295)
        self.assertEqual(rollback.point, OperatingPoint(1065, 1290))
        self.assertEqual(c.phase, TunePhase.MAX_CONFIRM)
        self.assertIsNone(c.shorter_target)
        self.assertIsNone(c.voltage_bridge_origin)
        self.assertEqual(c.pending_wins, 0)

    def test_timing_retest_never_bypasses_chip_caution_or_recovery(self):
        c = self.bridge_ascent()
        c.chip_caution = {"frequency_mhz": 1080, "voltage_mv": 1295}
        self.assertEqual(tick(c, 1085, 1295, error_pct=0.6).point, c.champion)
        self.assertIsNone(c.pending_retest)
        c = self.bridge_ascent()
        tick(c, 1085, 1295, error_pct=0.6)
        tick(c, 1065, 1295)
        self.assertEqual(c.sweep.target, OperatingPoint(1080, 1295))
        self.assertFalse(c.observe(sample(1070, 1295), can_optimize=False).changed)
        self.assertIsNone(c.sweep)
        self.assertIsNone(c.shorter_target)
        self.assertEqual(c.champion, OperatingPoint(1065, 1290))

    def test_single_reject_only_retries_a_shorter_route_on_clean_evidence(self):
        for warning in (dict(rejected_delta=1), dict(rejected_delta=1, error_pct=0.6)):
            c = tuner()
            for f in (1000, 1005, 1010):
                tick(c, f)
            self.assertEqual(tick(c, 1015, **warning).point, c.champion)
            self.assertEqual(c.pending_retest, OperatingPoint(1010, 1200))
            self.assertEqual(tick(c, 1000).point, OperatingPoint(1005, 1200))
            self.assertEqual(c.sweep.target, OperatingPoint(1010, 1200))
            tick(c, 1005)
            tick(c, 1010, **warning)
            self.assertEqual(c.pending_retest, OperatingPoint(1005, 1200))
            tick(c, 1000)
            tick(c, 1005, **warning)
            self.assertIsNone(c.pending_retest)

    def test_retest_requires_valid_failed_step_telemetry(self):
        for change in (dict(error_pct=1.1), dict(rejected_delta=2), dict(rejected_delta=None),
                       dict(accepted_delta=0), dict(output_current_max_a=25), dict(peak_power_w=40),
                       dict(domain_min_max_ratio=0.7), dict(collapsed_domain_indexes=(0,)),
                       dict(asic_temp_c=70), dict(power_w=39), dict(min_input_voltage_mv=4500),
                       dict(valid=False), dict(actual_frequency_mhz=1005), dict(fault_active=True),
                       dict(mean_hashrate_ghs=1800), dict(p10_hashrate_ghs=1700)):
            with self.subTest(change=change):
                c = tuner()
                tick(c, 1000)
                tick(c, 1005)
                d = tick(c, 1010, **{"rejected_delta": 1, **change})
                self.assertEqual(d.point, c.champion)
                self.assertIsNone(c.pending_retest)
                self.assertIsNone(c.sweep)
                self.assertTrue(c.voltage_probe_attempted)

    def test_retest_requires_fresh_baseline_and_non_stale_limits(self):
        for change in (dict(rejected_delta=1), dict(error_pct=0.6), dict(cap=1005), dict(target=2050),
                       dict(output_current_max_a=24.8), dict(peak_power_w=39.8), dict(accepted_delta=0)):
            with self.subTest(change=change):
                c = tuner()
                for f in (1000, 1005, 1010):
                    tick(c, f)
                tick(c, 1015, rejected_delta=1)
                self.assertIsNotNone(c.pending_retest)
                self.assertFalse(tick(c, 1000, **change).changed)
                self.assertIsNone(c.pending_retest)
                self.assertIsNone(c.sweep)
                self.assertEqual(c.role, TrialRole.CHAMPION)

    def test_interruption_cancels_retest_without_issuing_a_write(self):
        for allowed, changes in ((False, {}), (True, {"window_kind": "diagnostic"}),
                                 (True, {"output_current_max_a": None})):
            c = tuner()
            tick(c, 1000)
            tick(c, 1005)
            tick(c, 1010, rejected_delta=1)
            self.assertIsNotNone(c.pending_retest)
            decision = c.observe(sample(1000, **changes), can_optimize=allowed)
            self.assertFalse(decision.changed)
            self.assertIsNone(c.pending_retest)
            self.assertIsNone(c.challenger_kind)
            self.assertEqual(c.role, TrialRole.CHAMPION)

    def test_ordinary_and_high_fan_limits_gate_clock_and_voltage_trials_independently(self):
        for fan, enabled, fraction in ((70, True, 0.985), (96, True, 0.91), (96, False, 0.985)):
            with self.subTest(fan=fan, enabled=enabled):
                settings = {PROBE_FRACTION: 0.985, PRESSURE_FRACTION: 0.91, "fan_telemetry_enabled": enabled}
                c = tuner()
                c.max_power = 44
                c.update_policy(OptimizerPolicy.from_config(settings))
                timing = timing_controller(TimingMarginPolicy.from_config(settings))
                for delta in (-0.01, 0.01):
                    o = sample(1000, power_w=44*fraction + delta, fan_speed_pct=fan)
                    trial = c.preflight(o)
                    diagnosis = timing.voltage_safety(o)
                    for gate, result in (("power_guardband", trial), ("power_headroom", diagnosis)):
                        self.assertEqual(result["effective_limits"]["max_power_fraction"], fraction)
                        check = next(item for item in result["gates"] if item["name"] == gate)
                        self.assertEqual(check["passed"], delta < 0)
                        self.assertIn(f"{fraction * 100:g}%", check["detail"])
                        self.assertIn(f"{44 * fraction:g} W", check["detail"])

    def test_power_limits_are_identical_in_status_and_both_controllers(self):
        for value, expected in ((True, 0.95), (False, 0.95), (None, 0.95), ("", 0.95),
                                (float("nan"), 0.95), (0, 0.01), (7, 1.0), (0.987, 0.987)):
            with self.subTest(value=value):
                settings = {PROBE_FRACTION: value, PRESSURE_FRACTION: value}
                fractions = power_fractions(settings)
                self.assertEqual(fractions, {key: expected for key in settings})
                optimizer = OptimizerPolicy.from_config(settings)
                timing = TimingMarginPolicy.from_config(settings)
                self.assertEqual(optimizer.voltage_probe_max_power_fraction, expected)
                self.assertEqual(timing.max_power_fraction, expected)
                self.assertEqual(optimizer.cooling_pressure_max_power_fraction, expected)
                self.assertEqual(timing.cooling_pressure_max_power_fraction, expected)

    def test_effective_power_change_invalidates_final_ascent_and_prior_wins(self):
        for key in ("voltage_probe_max_power_fraction", "cooling_pressure_max_power_fraction"):
            with self.subTest(key=key):
                c = tuner()
                baseline = c.champion
                for _ in range(2):
                    for f in range(1000, 1026, 5):
                        tick(c, f)
                for f in range(1000, 1025, 5):
                    tick(c, f)
                self.assertTrue(c.sweep.promoting)
                self.assertEqual(c.pending_wins, 2)
                c.update_policy(replace(c.policy))
                self.assertTrue(c.sweep.promoting)
                c.update_policy(replace(c.policy, **{key: 0.90}))
                self.assertIsNone(c.sweep)
                self.assertIsNone(c.reference_before)
                self.assertFalse(c.profiles or c.paired_deltas or c.pending_wins)
                self.assertEqual(tick(c, 1025).point, baseline)
                self.assertEqual(c.champion, baseline)
                self.assertEqual(tick(c, 1000).point, OperatingPoint(1005, 1200))
                self.assertFalse(c.sweep.promoting)

    def test_power_change_clears_retest_and_restores_pre_bridge_anchor(self):
        c = tuner()
        for f in (1000, 1005, 1010):
            tick(c, f)
        tick(c, 1015, rejected_delta=1)
        c.voltage_bridge_origin = origin = OperatingPoint(1000, 1195)
        self.assertIsNotNone(c.pending_retest)
        c.update_policy(replace(c.policy, voltage_probe_max_power_fraction=0.98))
        self.assertIsNone(c.pending_retest)
        self.assertEqual(c.champion, origin)
        self.assertEqual(tick(c, 1000).point, origin)
        self.assertEqual(c.role, TrialRole.CHAMPION)

    def test_hardened_maximum_requires_effective_fractions_and_current_preflight(self):
        config_a = {PROBE_FRACTION: 0.90}
        stamp = {"criteria_version": autotune._optimizer_criteria(config_a)}
        self.assertTrue(autotune._hardened_maximum_resumable(stamp, config_a))
        for settings in ({}, {PROBE_FRACTION: 0.95}, {**config_a, PRESSURE_FRACTION: 0.88}):
            self.assertFalse(autotune._hardened_maximum_resumable(stamp, settings))
        c = tuner(maximum_soak_enabled=True, voltage_probe_max_power_fraction=0.90)
        c.resume_hardened_maximum(sample(1000, power_w=36.1, peak_power_w=36.3), reason="restart")
        self.assertIsNone(c.maximum_champion)
        self.assertEqual(c.phase, TunePhase.BASELINE)
        c.resume_hardened_maximum(sample(1000), reason="restart")
        self.assertEqual(c.phase, TunePhase.MAXIMUM_SOAK)
        c.update_policy(replace(c.policy, voltage_probe_max_power_fraction=0.99))
        self.assertIsNone(c.maximum_champion)
        self.assertEqual(c.phase, TunePhase.MAXIMIZE)

    def test_incomplete_raw_hardware_readings_cannot_authorize_a_retest(self):
        def aggregate(f, rejected, missing=None):
            rows = [dict(ts=5*i, temp=45, asic_temp=45, vr_temp=50, power=35,
                         hash_rate=f*2.04, frequency=f, core_voltage=1200, input_voltage_mv=5200,
                         output_current_a=23, expected_hashrate=f*2.04, domains=[0.51*f]*4,
                         error_pct=0.1, shares_accepted=3*i, shares_rejected=rejected if i > 16 else 0)
                    for i in range(36)]
            if missing == "no hardware data":
                for row in rows:
                    row.pop("error_pct")
                for row in rows[1:]:
                    row.pop("domains")
            elif missing:
                rows[6][missing[0]] = missing[1]
            stats = autotune._summarize_observation(rows)
            stats.update(window_duration_seconds=180, window_kind="qualification")
            return autotune._build_tuning_observation(stats, f, 1200)

        for missing in ("no hardware data", ("error_pct", None), ("error_pct", False),
                        ("domains", None), ("domains", [500] * 3), ("domains", [500]*3+[None])):
            with self.subTest(missing=missing):
                for where in ("rejected step", "fresh baseline"):
                    c = tuner()
                    for f in (1000, 1005, 1010):
                        tick(c, f)
                    failed = aggregate(1015, 1, missing if where == "rejected step" else None)
                    self.assertEqual(c.observe(failed, can_optimize=True).point, c.champion)
                    if where == "fresh baseline":
                        self.assertEqual(c.pending_retest, OperatingPoint(1010, 1200))
                        self.assertFalse(c.observe(aggregate(1000, 0, missing), can_optimize=True).changed)
                    self.assertIsNone(c.pending_retest)
                    self.assertIsNone(c.sweep)

    def test_retest_preserves_headroom_rules_and_is_cleared_by_reset(self):
        c = tuner()
        c.phase, c.maximum_champion = TunePhase.HOLD, c.champion
        for _ in range(6):
            tick(c, 1000)
        tick(c, 1005)
        tick(c, 1010)
        tick(c, 1015, rejected_delta=1)
        tick(c, 1000)
        self.assertEqual(c.sweep.target, OperatingPoint(1010, 1200))
        self.assertEqual(c.challenger_kind, "headroom_frequency")
        tick(c, 1005)
        tick(c, 1010, rejected_delta=1)
        self.assertIsNotNone(c.pending_retest)
        c.reset(c.champion, "external change")
        self.assertIsNone(c.pending_retest)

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
        self.assertEqual(c.recheck_required, 3)
        self.assertEqual(c.recheck_windows, 1)
        self.assertEqual(c.performance_retry.mode, "shorter clock")
        self.assertEqual(c.champion, OperatingPoint(1000, 1200))
        self.assertFalse(tick(c, 1000).changed)
        self.assertEqual(tick(c, 1000).point, OperatingPoint(1005, 1200))
        self.assertEqual(c.sweep.target, OperatingPoint(1020, 1200))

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
