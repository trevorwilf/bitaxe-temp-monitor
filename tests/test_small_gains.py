"""Reversible trials for small frequency gains and previously verified VCORE floors."""
import time
import unittest
from unittest.mock import patch

from hypertune import OperatingPoint, TunePhase
from scripts.simulate_tuning import warning_sample_a
from tests.test_sustained_search import sample, tick, tuner
from tests.test_timing_margin import controller as timing_controller


def narrow_route(*, rechecking=False):
    c = tuner()
    c.learned_voltage_floors = ((1025, 1280), (1035, 1285))
    c.verified_voltage_floors = c.learned_voltage_floors
    c.reset(OperatingPoint(1020, 1280), "qualified point")
    if rechecking:
        c.phase = TunePhase.MAXIMIZE
        c.recheck_misses = 1
        c.voltage_bridge_origin = OperatingPoint(1020, 1275)
    return c


def baseline(c, **changes):
    return tick(c, 1020, 1280, **changes)


def comparison(c, gain, **changes):
    """One ascent from 1020 at 1280 mV, returning to the same baseline."""
    tick(c, 1025, 1280)
    reference = 1020 * 2.04
    reading = dict(median_hashrate_ghs=reference + gain, mean_hashrate_ghs=reference + gain,
                   p10_hashrate_ghs=reference - 2 + gain)
    tick(c, 1030, 1280, **{**reading, **changes})
    return baseline(c)


class SmallClockTests(unittest.TestCase):
    def test_repeated_small_gains_earn_a_fresh_check_only(self):
        c = narrow_route()
        baseline(c)
        for gain in (29, 16, 13):
            result = comparison(c, gain)
        self.assertEqual(c.champion, OperatingPoint(1020, 1280))
        self.assertEqual(c.pending_wins, 1)
        self.assertEqual(c.sweep.target, OperatingPoint(1030, 1280))
        self.assertFalse(c.sweep.promoting)
        self.assertIn("fresh", result.reason.lower())
        self.assertEqual(c.status()["sustained_search"]["consistent_gains"], 3)
        result = comparison(c, 25)
        self.assertTrue(c.sweep.promoting)
        self.assertEqual(result.point, OperatingPoint(1025, 1280))
        self.assertEqual(c.champion.frequency_mhz, 1020)
        self.assertEqual(tick(c, 1025, 1280).point.frequency_mhz, 1030)
        self.assertTrue(tick(c, 1030, 1280).details["promoted"])
        self.assertEqual(c.champion, OperatingPoint(1030, 1280))
        self.assertEqual(c.status()["sustained_search"]["consistent_gains"], 0)

    def test_extra_check_is_bounded_and_never_counts_as_a_win(self):
        c = narrow_route()
        baseline(c)
        for gain in (27, 14, 14, 14):
            comparison(c, gain)
        self.assertEqual(c.champion.frequency_mhz, 1020)
        self.assertFalse(c.pending_wins)
        self.assertFalse(c.sweep and c.sweep.target.frequency_mhz == 1030)
        self.assertFalse(c.status()["sustained_search"]["consistent_gains"])

    def test_score_requires_mean_lower_tail_and_material_gain_each_time(self):
        for changes in (dict(mean_hashrate_ghs=2075), dict(p10_hashrate_ghs=2075),
                        dict(median_hashrate_ghs=2081.67), dict(median_hashrate_ghs=2085.78)):
            with self.subTest(**changes):
                c = narrow_route()
                baseline(c)
                comparison(c, 27)
                comparison(c, 14, **changes)
                comparison(c, 13)
                self.assertEqual(c.champion.frequency_mhz, 1020)
                self.assertFalse(c.sweep and c.sweep.target.frequency_mhz == 1030)

    def test_two_weak_deltas_cannot_be_rescued_by_a_single_spike(self):
        for gains in ((4.98, 0.87), (13, 14)):
            c = narrow_route()
            baseline(c)
            for gain in gains:
                comparison(c, gain)
            self.assertEqual(c.champion.frequency_mhz, 1020)
            self.assertFalse(c.pending_wins)
            self.assertFalse(c.sweep and c.sweep.target.frequency_mhz == 1030)

    def test_interruption_and_invalid_ascent_discard_evidence(self):
        for interrupt in (True, False):
            c = narrow_route()
            baseline(c)
            comparison(c, 28)
            comparison(c, 13)
            if interrupt:
                c.interrupt_search("disconnected")
            else:
                tick(c, 1025, 1280, collapsed_domain_indexes=(1,))
            self.assertEqual(c.champion, OperatingPoint(1020, 1280))
            self.assertFalse(c.pending_wins)
            self.assertEqual(c.status()["sustained_search"]["consistent_gains"], 0)


    def test_unavailable_optimizer_or_diagnostics_break_a_sequence(self):
        for voltage in (False, True):
            for gap in ("hold", "diagnostic", "disabled", "current"):
                with self.subTest(voltage=voltage, gap=gap):
                    c = narrow_route(rechecking=voltage)
                    c._provisional_voltage = lambda *_: False
                    baseline(c)
                    if voltage:
                        tick(c, 1020, 1285)
                        baseline(c)
                    else:
                        comparison(c, 28)
                        comparison(c, 13)
                    self.assertEqual(c.pending_wins, 1)
                    o = sample(c.challenger.frequency_mhz, c.challenger.voltage_mv)
                    if gap == "diagnostic":
                        o.window_kind = "diagnostic"
                    if gap == "disabled":
                        c.policy.enabled = False
                    if gap == "current":
                        o.output_current_max_a = 25.5
                    result = c.observe(o, can_optimize=gap != "hold")
                    if not voltage and gap == "current":
                        self.assertEqual(result.point, OperatingPoint(1020, 1280))
                    else:
                        self.assertFalse(result.changed)
                    self.assertFalse(c.pending_wins)
                    self.assertFalse(c.comparison_retry)
                    self.assertFalse(c.consistent_gains)
                    self.assertIsNone(c.voltage_target_mhz)
                    self.assertIsNone(c.challenger)
                    self.assertIsNone(c.sweep)

    def test_incomplete_return_cannot_keep_a_win(self):
        c = narrow_route()
        baseline(c)
        comparison(c, 29)
        tick(c, 1025, 1280)
        tick(c, 1030, 1280)
        c.reference_before = None
        self.assertTrue(baseline(c).details["discarded"])
        self.assertFalse(c.consistent_gains)
        self.assertFalse(c.pending_wins)
        self.assertIsNone(c.pending_candidate)


class SimulationTests(unittest.TestCase):
    def test_warning_injection_never_accidentally_trips(self):
        for warning, trip in ((27, 28), (29.5, 29.8), (29.799, 29.8)):
            value = warning_sample_a(warning, trip)
            self.assertGreaterEqual(value, warning)
            self.assertLess(value, trip)
        self.assertIsNone(warning_sample_a(30, 30))


class LearnedFloorTests(unittest.TestCase):
    def test_timing_controller_excludes_expired_and_unverified_floors_from_lookahead(self):
        timing = timing_controller()
        now = time.time()
        for f, verified, provisional, expires in (
                (1015, True, False, now - 2), (1025, True, False, now + 600),
                (1035, False, False, now + 600), (1045, True, True, now + 600)):
            timing.learned_floors[str(f)] = dict(frequency_mhz=f, voltage_mv=1285, aba_verified=verified,
                                                 provisional=provisional, expires_at_epoch=expires)
        self.assertEqual(timing.learned_floor_entries(verified_only=True), [(1025, 1285)])
        self.assertEqual(timing.learned_floor_entries(), [(1025, 1285), (1035, 1285), (1045, 1285)])

    def test_retry_checks_verified_voltage_then_opens_wider_staged_trial(self):
        c = narrow_route(rechecking=True)
        d = baseline(c)
        self.assertEqual(d.point, OperatingPoint(1020, 1285))
        self.assertEqual(c.status()["sustained_search"]["voltage_target_mhz"], 1045)
        self.assertEqual(tick(c, 1020, 1285).point, OperatingPoint(1020, 1280))
        d = baseline(c)
        self.assertTrue(d.details["promoted"])
        self.assertEqual(c.voltage_bridge_origin, OperatingPoint(1020, 1275))
        self.assertEqual(tick(c, 1020, 1285).point, OperatingPoint(1025, 1285))
        self.assertEqual(c.sweep.target, OperatingPoint(1045, 1285))
        self.assertIsNone(c.status()["sustained_search"]["voltage_target_mhz"])
        for f in (1025, 1030, 1035, 1040):
            self.assertEqual(tick(c, f, 1285).point, OperatingPoint(f + 5, 1285))
        self.assertEqual(tick(c, 1045, 1285).point, OperatingPoint(1020, 1285))

    def test_only_an_accessible_verified_floor_can_widen_a_retry(self):
        for reason in ("first", "provisional", "ceiling", "chip", "clock", "target", "current",
                       "power", "budget", "large_step"):
            with self.subTest(reason=reason):
                c = narrow_route(rechecking=reason != "first")
                if reason == "provisional":
                    c.verified_voltage_floors = ()
                if reason == "ceiling":
                    c.max_voltage = 1280
                if reason == "chip":
                    c.chip_caution = dict(frequency_mhz=1035, voltage_mv=1285)
                if reason == "budget":
                    c.policy.max_voltage_climb_mv = 5
                if reason == "large_step":
                    c.learned_voltage_floors = c.verified_voltage_floors = ((1035, 1290),)
                changes = {"clock": dict(cap=1030), "target": dict(target=2102),
                           "current": dict(output_current_max_a=24.4), "power": dict(peak_power_w=39.0)}
                result = baseline(c, **changes.get(reason, {}))
                self.assertEqual(result.point, OperatingPoint(1025, 1280))
                self.assertEqual(c.sweep.target, OperatingPoint(1030, 1280))

    def test_hold_can_select_a_wider_trial_only_after_stability_countdown(self):
        c = narrow_route()
        c.phase = TunePhase.HOLD
        c.maximum_champion = c.champion
        for _ in range(c.recheck_required - 1):
            self.assertFalse(baseline(c).changed)
        self.assertEqual(baseline(c).point, OperatingPoint(1020, 1285))
        self.assertEqual(c.phase, TunePhase.MAXIMIZE)
        self.assertEqual(c.recheck_misses, 1)

    def test_changed_destination_or_unhealthy_return_invalidates_voltage_trial(self):
        for fault in ("expiry", "amp", "runtime", "target", "reject", "missing_domain"):
            with self.subTest(fault=fault):
                c = narrow_route(rechecking=True)
                baseline(c)
                tick(c, 1020, 1285)
                if fault == "expiry":
                    c.verified_voltage_floors = ()
                changes = {"amp": dict(output_current_max_a=24.4), "runtime": dict(cap=1030),
                           "target": dict(target=2102), "reject": dict(rejected_delta=1),
                           "missing_domain": dict(domain_hashrates_ghs=(510, 510, 510))}
                result = baseline(c, **changes.get(fault, {}))
                self.assertNotEqual(result.point, OperatingPoint(1020, 1285))
                self.assertFalse(c.pending_wins)
                self.assertIsNone(c.status()["sustained_search"]["voltage_target_mhz"])

    def test_mild_voltage_scatter_gets_one_retry_and_then_needs_a_real_confirmation(self):
        c = narrow_route(rechecking=True)
        baseline(c)
        tick(c, 1020, 1285, median_hashrate_ghs=2052.4, p10_hashrate_ghs=2051, error_pct=.005)
        result = baseline(c)
        self.assertEqual(c.pending_wins, 0)
        self.assertEqual(result.point, OperatingPoint(1020, 1285))
        self.assertTrue(c.comparison_retry)
        tick(c, 1020, 1285)
        self.assertTrue(baseline(c).details.get("promoted"))
        self.assertEqual(c.champion, OperatingPoint(1020, 1285))
        self.assertEqual(c.voltage_bridge_origin, OperatingPoint(1020, 1275))

    def test_a_lower_tail_dip_on_voltage_alone_is_repeated_once(self):
        # Dec 25 at 1100/1330: tail -25.2 GH/s against 21.3 of noise, with fewer errors.
        dip = dict(median_hashrate_ghs=2030, mean_hashrate_ghs=2035, p10_hashrate_ghs=2008, error_pct=.005)
        for changes, repeated in (({}, True), (dict(error_pct=.7), False), (dict(error_pct=None), False),
                                  (dict(p10_hashrate_ghs=1960), False), (dict(rejected_delta=1), False),
                                  (dict(collapsed_domain_indexes=(1,)), False)):
            with self.subTest(**changes):
                c = tuner()
                self.assertEqual(tick(c, 1000, error_pct=.6).point, OperatingPoint(1000, 1205))
                self.assertIsNone(c.voltage_target_mhz)
                self.assertEqual(c.challenger_kind, "max_voltage")
                tick(c, 1000, 1205, **{**dip, **changes})
                result = tick(c, 1000, error_pct=.6)
                self.assertEqual(c.last_comparison["outcome"], "reject")
                self.assertEqual(result.point == OperatingPoint(1000, 1205), repeated)
                self.assertFalse(c.pending_wins)
                self.assertEqual(c.champion, OperatingPoint(1000, 1200))
                if repeated:
                    self.assertEqual(c.last_comparison["failed_metric"], "lower_tail")
                    tick(c, 1000, 1205, **dip)
                    self.assertNotEqual(tick(c, 1000, error_pct=.6).point, OperatingPoint(1000, 1205))
                    self.assertFalse(c.pending_wins)

    def test_provisional_voltage_rolls_back_unless_a_clock_wins(self):
        c = narrow_route(rechecking=True)
        baseline(c)
        tick(c, 1020, 1285)
        self.assertTrue(baseline(c).details["promoted"])
        self.assertEqual(c.voltage_bridge_origin, OperatingPoint(1020, 1275))
        self.assertEqual(c.interrupt_search("network lost"), OperatingPoint(1020, 1275))

    def test_caution_and_cooling_pressure_keep_two_voltage_comparisons(self):
        c = narrow_route(rechecking=True)
        o = sample(1020, 1285)
        self.assertTrue(c._provisional_voltage("max_voltage", o, o, o))
        for kind in ("max_frequency", "headroom_frequency", "eff_voltage"):
            self.assertFalse(c._provisional_voltage(kind, o, o, o))
        with patch.object(c, "_cooling_pressure", return_value={"active": True}):
            self.assertFalse(c._provisional_voltage("max_voltage", o, o, o))
        c.chip_caution = dict(frequency_mhz=1045, voltage_mv=1285)
        self.assertFalse(c._provisional_voltage("max_voltage", o, o, o))

    def test_failed_voltage_never_earns_an_unbounded_retry(self):
        for fault in ({}, dict(rejected_delta=1), dict(error_pct=.7), dict(power_w=39.5, peak_power_w=39.7),
                      dict(accepted_delta=0), dict(asic_telemetry_complete=False), dict(actual_voltage_mv=1280),
                      dict(domain_hashrates_ghs=(510, 510, 0, 510)), dict(mean_hashrate_ghs=2000),
                      dict(p10_hashrate_ghs=1970), dict(median_hashrate_ghs=2010)):
            with self.subTest(**fault):
                c = narrow_route(rechecking=True)
                baseline(c)
                for _ in range(1 if fault else 2):
                    reading = dict(median_hashrate_ghs=2052, p10_hashrate_ghs=2051, error_pct=.005)
                    tick(c, 1020, 1285, **{**reading, **fault})
                    result = baseline(c)
                self.assertNotEqual(result.point, OperatingPoint(1020, 1285))
                self.assertFalse(c.pending_wins)
                self.assertFalse(c.comparison_retry)
                if fault:
                    self.assertEqual(c.champion, OperatingPoint(1020, 1275))
                    self.assertIsNone(c.shorter_target)
                else:
                    self.assertEqual(c.champion, OperatingPoint(1020, 1280))
                    self.assertEqual(c.shorter_target, OperatingPoint(1030, 1280))
                    self.assertEqual(result.point, OperatingPoint(1025, 1280))
