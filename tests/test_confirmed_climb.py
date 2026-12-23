"""Tests for history-guided, reversible Gamma 601 experiments."""
import unittest

from hypertune import OperatingPoint, ShareCounters, TunePhase
from tests.test_small_gains import baseline, narrow_route
from tests.test_sustained_search import tick, tuner


class ConfirmedRouteTests(unittest.TestCase):
    def test_known_destination_shortens_only_an_eligible_span(self):
        for changes, expected in (({}, 1020), ({"cap": 1010}, 1010), ({"target": 2061}, 1010)):
            with self.subTest(**changes):
                c = tuner()
                c.confirmed_points = ((1050, 1295), (1020, 1200))
                d = tick(c, 1000, **changes)
                self.assertEqual(d.point, OperatingPoint(1005, 1200))
                self.assertEqual(c.sweep.target.frequency_mhz, expected)
                self.assertEqual(c.pending_wins, 0)
                self.assertEqual(c.status()["sustained_search"]["historical_target"],
                                 {"frequency_mhz": 1050, "voltage_mv": 1295})

    def test_history_does_not_grant_voltage_or_hide_an_issue(self):
        c = narrow_route()
        c.confirmed_points = ((1040, 1285),)
        c.verified_voltage_floors = ()
        self.assertEqual(baseline(c).point, OperatingPoint(1025, 1280))
        self.assertEqual(c.sweep.target, OperatingPoint(1030, 1280))
        c = narrow_route()
        c.confirmed_points = ((1040, 1285),)
        c.chip_caution = dict(frequency_mhz=1030, voltage_mv=1280)
        self.assertEqual(baseline(c).point, OperatingPoint(1025, 1280))
        self.assertEqual(c.sweep.target, OperatingPoint(1025, 1280))

    def test_requalify_at_lower_clock_then_measure_every_step(self):
        c = narrow_route()
        c.confirmed_points = ((1050, 1295), (1040, 1285))
        d = baseline(c)
        for attempt in (1, 2):
            self.assertEqual(d.point, OperatingPoint(1020, 1285))
            self.assertEqual(c.voltage_target_mhz, 1040)
            # Losing the hint on a band change cannot enlarge the comparison.
            c.confirmed_points = ()
            self.assertEqual(tick(c, 1020, 1285).point, OperatingPoint(1020, 1280))
            d = baseline(c)
            self.assertEqual(bool(d.details.get("promoted")), attempt == 2)
        self.assertEqual(c.champion, OperatingPoint(1020, 1285))
        self.assertEqual(c.pending_wins, 0)
        for f in (1020, 1025, 1030, 1035):
            self.assertEqual(tick(c, f, 1285).point, OperatingPoint(f+5, 1285))
            self.assertEqual(c.sweep.target, OperatingPoint(1040, 1285))
        self.assertEqual(tick(c, 1040, 1285).point, OperatingPoint(1020, 1285))
        self.assertEqual(c.champion.frequency_mhz, 1020)

    def test_history_cannot_override_current_power_domains_or_temperature(self):
        for bad in (dict(output_current_max_a=24.95), dict(peak_power_w=39.7),
                    dict(collapsed_domain_indexes=(2,)), dict(accepted_delta=0),
                    dict(min_input_voltage_mv=4900), dict(asic_temp_c=65), dict(rejected_delta=1)):
            with self.subTest(**bad):
                c = narrow_route()
                c.policy.min_input_voltage_mv = 5000
                c.max_temperature = 65
                c.confirmed_points = ((1040, 1285),)
                self.assertFalse(baseline(c, **bad).changed)
                self.assertIsNone(c.voltage_target_mhz)


def miss_wide(c, **changes):
    """A higher median with a failing 10th percentile, as on December 20."""
    baseline(c)
    tick(c, 1020, 1285, **{**dict(median_hashrate_ghs=2103, mean_hashrate_ghs=2090,
                                  p10_hashrate_ghs=2039), **changes})
    return baseline(c)


class FallbackTests(unittest.TestCase):
    def test_single_reject_on_voltage_fallback_keeps_the_last_clean_step(self):
        c = narrow_route(rechecking=True)
        miss_wide(c)
        self.assertEqual(c.shorter_target, OperatingPoint(1030, 1280))
        tick(c, 1025, 1280)
        self.assertEqual(tick(c, 1030, 1280, rejected_delta=1).point, c.champion)
        self.assertEqual(c.pending_retest, OperatingPoint(1025, 1280))
        self.assertEqual(baseline(c).point, OperatingPoint(1025, 1280))
        self.assertEqual(c.voltage_bridge_origin, OperatingPoint(1020, 1275))
        self.assertEqual(c.pending_wins, 0)

    def test_december_20_replay_uses_the_last_qualified_voltage(self):
        c = narrow_route(rechecking=True)
        d = miss_wide(c)
        self.assertEqual(d.point, OperatingPoint(1025, 1280))
        self.assertEqual(c.shorter_target, OperatingPoint(1030, 1280))
        self.assertEqual(c.pending_wins, 0)
        self.assertEqual(c.voltage_bridge_origin, OperatingPoint(1020, 1275))
        self.assertIsNone(c.voltage_target_mhz)
        self.assertEqual(tick(c, 1025, 1280).point, OperatingPoint(1030, 1280))
        self.assertEqual(tick(c, 1030, 1280).point, OperatingPoint(1020, 1280))
        self.assertEqual(baseline(c).point, OperatingPoint(1025, 1280))
        self.assertEqual(c.pending_wins, 1)
        for _ in range(2):
            tick(c, 1025, 1280)
            d = tick(c, 1030, 1280)
            if d.changed:
                baseline(c)
        self.assertTrue(d.details["promoted"])
        self.assertEqual(c.champion, OperatingPoint(1030, 1280))
        self.assertIsNone(c.shorter_target)
        self.assertIsNone(c.voltage_bridge_origin)

    def test_wide_miss_can_also_use_an_already_qualified_baseline(self):
        c = narrow_route()
        c.confirmed_points = ((1040, 1285),)
        d = miss_wide(c)
        self.assertIsNone(c.voltage_bridge_origin)
        self.assertEqual(d.point, OperatingPoint(1025, 1280))
        self.assertEqual(c.shorter_target, OperatingPoint(1030, 1280))
        self.assertEqual(c.pending_wins, 0)

    def test_failed_shorter_clock_rolls_back_all_unproductive_voltage(self):
        c = narrow_route(rechecking=True)
        miss_wide(c)
        tick(c, 1025, 1280)
        tick(c, 1030, 1280, median_hashrate_ghs=2064, mean_hashrate_ghs=2064)
        d = baseline(c)
        self.assertEqual(d.point, OperatingPoint(1020, 1275))
        self.assertIsNone(c.shorter_target)
        self.assertIsNone(c.voltage_bridge_origin)
        self.assertEqual(c.phase, TunePhase.MAX_CONFIRM)
        self.assertEqual(c.pending_wins, 0)

    def test_no_shorter_path_after_a_fault_or_material_regression(self):
        for changes in (dict(error_pct=0.8), dict(rejected_delta=1), dict(fault_active=True),
                        dict(p10_hashrate_ghs=1925), dict(accepted_delta=0), dict(mean_hashrate_ghs=1990),
                        dict(actual_voltage_mv=1280), dict(peak_power_w=40), dict(vr_temp_c=100),
                        dict(output_current_max_a=25.1), dict(collapsed_domain_indexes=(3,))):
            with self.subTest(**changes):
                c = narrow_route(rechecking=True)
                d = miss_wide(c, **changes)
                self.assertEqual(d.point, OperatingPoint(1020, 1275))
                self.assertIsNone(c.shorter_target)
                self.assertIsNone(c.performance_retry)

    def test_interrupt_during_shorter_route_restores_original_anchor(self):
        c = narrow_route(rechecking=True)
        miss_wide(c)
        self.assertEqual(c.interrupt_search("power changed"), OperatingPoint(1020, 1275))
        self.assertIsNone(c.shorter_target)
        self.assertEqual(tick(c, 1025, 1280).point, c.champion)


def counted(c, f, **updates):
    """Continuous, classified AxeOS counters across all legs of a trial."""
    c.test_total = getattr(c, "test_total", 0) + 28
    data = dict(share_counts=ShareCounters(c.test_total, 0, 0), stale_delta=0)
    return tick(c, f, 1280, **{**data, **updates})


def clock_pair(c, gain, *, step=10, mean=None, tail=None, **updates):
    if step == 10:
        counted(c, 1025)
    ref = 1020 * 2.04
    counted(c, 1020 + step, median_hashrate_ghs=ref + gain,
            mean_hashrate_ghs=ref + (gain if mean is None else mean),
            p10_hashrate_ghs=ref - 2 + (gain if tail is None else tail), **updates)
    return counted(c, 1020)


class PairedEvidenceTests(unittest.TestCase):
    def test_two_sets_required_and_final_ascent_still_measured(self):
        c = narrow_route()
        counted(c, 1020)
        for group in range(2):
            for index in (1, 2, 3):
                d = clock_pair(c, 15)
                self.assertEqual(c.status()["sustained_search"]["clock_pairs"], index % 3)
                self.assertEqual(c.pending_wins, group + int(index == 3))
                self.assertEqual(c.champion, OperatingPoint(1020, 1280))
                self.assertEqual(d.point, OperatingPoint(1025, 1280))
                self.assertEqual(c.sweep.promoting, index == 3 and group == 1)
        self.assertAlmostEqual(c.last_comparison["paired_work_ghs"], 15)
        self.assertEqual(counted(c, 1025).point.frequency_mhz, 1030)
        self.assertTrue(counted(c, 1030).details["promoted"])
        self.assertEqual(c.champion, OperatingPoint(1030, 1280))
        self.assertEqual(c.pending_wins, 0)

    def test_a_single_strong_comparison_cannot_replace_a_started_set(self):
        c = narrow_route()
        counted(c, 1020)
        clock_pair(c, -5)
        clock_pair(c, 44)
        self.assertEqual((len(c.clock_pairs), c.pending_wins), (2, 0))
        clock_pair(c, 0)
        self.assertFalse(c.pending_wins)
        self.assertFalse(c.clock_pairs)
        self.assertEqual(c.last_comparison["outcome"], "reject")

    def test_positive_median_alone_and_weak_lower_tail_do_not_count(self):
        for step, gain, changes in ((10, 16, dict(mean=0)), (10, 15, dict(tail=-12)),
                                    (5, 15, dict(tail=-1)), (5, 3, {})):
            with self.subTest(step=step, gain=gain, **changes):
                c = narrow_route()
                if step == 5:
                    c.learned_voltage_floors = ((1030, 1285),)
                    c.verified_voltage_floors = ()
                counted(c, 1020)
                for _ in range(3):
                    clock_pair(c, gain, step=step, **changes)
                self.assertEqual(c.last_comparison["outcome"], "reject")
                self.assertEqual(c.pending_wins, 0)
                self.assertEqual(c.champion, OperatingPoint(1020, 1280))

    def test_share_reset_loss_and_inter_window_rejection_invalidate_a_set(self):
        for counters in (None, ShareCounters(1, 0, 0), ShareCounters(168, 1, 1)):
            with self.subTest(counters=counters):
                c = narrow_route()
                counted(c, 1020)
                clock_pair(c, 13)
                self.assertEqual(len(c.clock_pairs), 1)
                clock_pair(c, 40, share_counts=counters)
                self.assertFalse(c.clock_pairs)
                self.assertEqual(c.pending_wins, 0)
                self.assertTrue(c.last_rejection_unsafe)
                self.assertIsNone(c.performance_retry)
                self.assertNotEqual(c.challenger_kind, "max_voltage")

    def test_interrupt_or_lost_headroom_discards_all_evidence(self):
        for interrupt in (True, False):
            c = narrow_route()
            counted(c, 1020)
            clock_pair(c, 15)
            if interrupt:
                c.interrupt_search("policy change")
            else:
                counted(c, 1025, output_current_max_a=25.1)
            self.assertFalse(c.clock_pairs)
            self.assertEqual(c.pending_wins, 0)
            self.assertIsNone(c.shorter_target)
            self.assertEqual(c.champion, OperatingPoint(1020, 1280))

    def test_discard_partial_set_on_stale_and_require_clean_replacement(self):
        c = narrow_route()
        counted(c, 1020)
        clock_pair(c, 15)
        self.assertEqual(len(c.clock_pairs), 1)
        d = counted(c, 1025, share_counts=ShareCounters(140, 1, 1), stale_delta=1, rejected_delta=1)
        self.assertFalse(d.changed)
        self.assertFalse(c.clock_pairs)
        self.assertEqual(c.stale_retry_point, OperatingPoint(1025, 1280))
        d = counted(c, 1025, share_counts=ShareCounters(168, 1, 1))
        self.assertIsNone(c.stale_retry_point)
        self.assertEqual(d.point, OperatingPoint(1030, 1280))
        self.assertEqual(c.pending_wins, 0)

    def test_a_clean_single_win_does_not_require_extra_windows(self):
        c = narrow_route()
        counted(c, 1020)
        clock_pair(c, 30)
        self.assertEqual(c.pending_wins, 1)
        self.assertFalse(c.clock_pairs)
        clock_pair(c, 30)
        self.assertTrue(c.sweep.promoting)


class ChangedExperimentTests(unittest.TestCase):
    @staticmethod
    def plateau(c):
        c.phase, c.maximum_champion = TunePhase.HOLD, c.champion
        for _ in range(c.recheck_required):
            d = tick(c, 1000)
        return d

    @staticmethod
    def flat(c, step):
        for f in range(1005, 1000 + step + 1, 5):
            tick(c, f, median_hashrate_ghs=2040, mean_hashrate_ghs=2040, p10_hashrate_ghs=2038)
        return tick(c, 1000)

    def test_single_reject_on_shorter_hold_probe_restarts_from_baseline(self):
        c = tuner()
        self.plateau(c)
        self.flat(c, 25)
        tick(c, 1000)
        tick(c, 1000)
        self.assertEqual(c.shorter_target, OperatingPoint(1020, 1200))
        for f in (1005, 1010, 1015):
            tick(c, f)
        self.assertEqual(tick(c, 1020, rejected_delta=1).point, c.champion)
        self.assertEqual(c.pending_retest, OperatingPoint(1015, 1200))
        self.assertEqual(tick(c, 1000).point, OperatingPoint(1005, 1200))
        self.assertEqual(c.sweep.target, OperatingPoint(1015, 1200))
        self.assertEqual(c.challenger_kind, "headroom_frequency")

    def test_hold_moves_from_wide_to_short_to_a_separate_voltage_test(self):
        c = tuner()
        self.plateau(c)
        self.assertEqual(c.sweep.target.frequency_mhz, 1025)
        self.flat(c, 25)
        self.assertEqual(c.recheck_required, 3)
        self.assertFalse(tick(c, 1000).changed)
        tick(c, 1000)
        self.assertEqual(c.sweep.target.frequency_mhz, 1020)
        self.flat(c, 20)
        self.assertEqual(c.status()["sustained_search"]["next_experiment"], "voltage")
        self.assertEqual(c.recheck_required, 6)
        for _ in range(4):
            self.assertFalse(tick(c, 1000).changed)
        d = tick(c, 1000)
        self.assertEqual(d.point, OperatingPoint(1000, 1205))
        self.assertEqual(c.challenger_kind, "max_voltage")
        self.assertIsNone(c.performance_retry)

    def test_shortened_wait_cannot_survive_an_eligibility_gap(self):
        for bad in (dict(rejected_delta=1), dict(asic_telemetry_complete=False),
                    dict(output_current_max_a=25.1), dict(accepted_delta=0)):
            c = tuner()
            self.plateau(c)
            self.flat(c, 25)
            self.assertIsNotNone(c.performance_retry)
            self.assertFalse(tick(c, 1000, **bad).changed)
            self.assertIsNone(c.performance_retry)
            self.assertEqual(c.recheck_windows, 0)
            self.assertEqual(c.recheck_required, 12)

    def test_longer_qualification_and_soak_policy_take_precedence(self):
        c = tuner(qualification_windows=9)
        self.plateau(c)
        self.flat(c, 25)
        self.assertEqual(c.recheck_required, 9)
        c = tuner(maximum_soak_enabled=True)
        self.plateau(c)
        self.flat(c, 25)
        self.assertIsNone(c.performance_retry)
        self.assertEqual(c.recheck_required, 12)
