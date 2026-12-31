"""Tests for history-guided, reversible Gamma 601 experiments."""
import unittest

from hypertune import OperatingPoint, ShareCounters, TunePhase
from tests.test_small_gains import baseline, narrow_route
from tests.test_sustained_search import sample, tick, tuner


class ConfirmedRouteTests(unittest.TestCase):
    def test_narrow_selection_needs_two_confirmed_matches(self):
        for hints, expected in [(((1025, 1280),), 1030), (((1025, 1280), (1030, 1280)), 1025)]:
            c = narrow_route()
            c.confirmed_points = ((1025, 1280), (1030, 1280))
            c.intake_points = hints
            self.assertEqual(baseline(c).point, OperatingPoint(1025, 1280))
            self.assertEqual(c.sweep.target.frequency_mhz, expected)

    def test_only_a_better_confirmed_direct_route_avoids_optional_voltage(self):
        for better in (True, False):
            c = narrow_route()
            c.confirmed_points = ((1030, 1280), (1040, 1285))
            c.intake_points = c.confirmed_points if better else c.confirmed_points[::-1]
            d = baseline(c)
            self.assertEqual(d.point, OperatingPoint(1025, 1280) if better else OperatingPoint(1020, 1285))
            self.assertFalse(c.pending_wins)

    def test_matched_air_ranks_only_confirmed_reachable_settings(self):
        c = tuner()
        c.confirmed_points = ((1025, 1200), (1020, 1200))
        c.intake_points = ((1015, 1200), (1025, 1205), (1020, 1200))
        self.assertEqual(tick(c, 1000).point, OperatingPoint(1005, 1200))
        self.assertEqual(c.sweep.target, OperatingPoint(1020, 1200))
        self.assertFalse(c.pending_wins)
        c.reset(c.champion, "new context")
        self.assertFalse(c.intake_points)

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
        self.assertEqual(baseline(c).point, OperatingPoint(1020, 1285))
        self.assertEqual(c.voltage_target_mhz, 1040)
        # Losing the hint on a band change cannot enlarge the comparison.
        c.confirmed_points = ()
        self.assertEqual(tick(c, 1020, 1285).point, OperatingPoint(1020, 1280))
        self.assertTrue(baseline(c).details.get("promoted"))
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
                # Just under the current warning the only allowed move is to less load.
                down = OperatingPoint(1020, 1275) if "output_current_max_a" in bad else None
                self.assertEqual(baseline(c, **bad).point, down)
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


class PooledEvidenceTests(unittest.TestCase):
    """A step of 10 MHz promises 20 GH/s. One comparison scatters by about 23.

    Recorded steps were real at least 70% of the time, so a set starts from there. A
    mean above half the promise settles it. Turning a step down takes clear evidence."""

    def route(self):
        c = narrow_route()
        counted(c, 1020)
        return c

    def pool(self, c):
        return c.status()["sustained_search"]["clock_evidence"]

    def test_draft_discards_previous_pool_and_retries_only_once(self):
        c = self.route()
        clock_pair(c, 4)
        for _ in range(2):
            clock_pair(c, 50, asic_temp_c=42)
            self.assertEqual(c.last_comparison["failed_metric"], "intake_drift")
            self.assertEqual(self.pool(c), 0)
            self.assertEqual(c.champion, OperatingPoint(1020, 1280))
        self.assertIsNone(c.sweep)

    def test_extra_chip_heat_at_the_same_intake_is_comparable(self):
        c = self.route()
        clock_pair(c, 35, asic_temp_c=46.74, power_w=37, peak_power_w=37.3)
        self.assertAlmostEqual(c.last_comparison["intake_offset_c"], 0)
        self.assertTrue(c.sweep.promoting)

    def small_step(self):
        c = narrow_route()
        c.learned_voltage_floors = ((1025, 1280), (1030, 1285))
        c.verified_voltage_floors = ()
        counted(c, 1020)
        return c

    def test_repeated_small_gains_save_two_trials_but_still_require_the_ascent(self):
        c = self.small_step()
        for n in range(3):
            d = clock_pair(c, 4, step=5)
            self.assertEqual(c.last_comparison["clock_comparisons"], n + 1)
            self.assertEqual(c.sweep.promoting, n == 2)
        self.assertEqual(c.champion, OperatingPoint(1020, 1280))
        self.assertEqual(d.point, OperatingPoint(1025, 1280))
        self.assertTrue(counted(c, 1025).details["promoted"])

    def test_outlier_or_missing_mean_work_cannot_shortcut_a_small_step(self):
        for gains, changes in [((-1, -1, 13), {}), ((11, 11, 11), dict(mean=-1)),
                               ((4, 4, 4), dict(tail=-45))]:
            c = self.small_step()
            for gain in gains:
                clock_pair(c, gain, step=5, **changes)
            self.assertEqual(c.last_comparison["outcome"], "remeasure")
            self.assertFalse(c.sweep.promoting)

    def test_five_flat_small_steps_cannot_win_on_prior_alone(self):
        c = self.small_step()
        for _ in range(5):
            clock_pair(c, 0, step=5)
        self.assertGreater(c.last_comparison["clock_score"], 0)
        self.assertEqual(c.last_comparison["outcome"], "reject")
        self.assertEqual(c.champion.frequency_mhz, 1020)

    def test_half_the_promise_is_enough_at_once_but_less_is_repeated(self):
        for gain, outcome in ((11, "win"), (9, "remeasure"), (-30, "remeasure")):
            with self.subTest(gain=gain):
                c = self.route()
                clock_pair(c, gain)
                self.assertEqual(c.last_comparison["outcome"], outcome)
                self.assertEqual(c.sweep.promoting, outcome == "win")
                self.assertEqual(c.champion, OperatingPoint(1020, 1280))

    def test_small_gains_settle_after_five_and_final_ascent_is_still_measured(self):
        c = self.route()
        for n in range(1, 6):
            d = clock_pair(c, 8)
            self.assertEqual(c.last_comparison["clock_comparisons"], n)
            self.assertEqual(self.pool(c), n % 5)
            self.assertEqual(c.champion, OperatingPoint(1020, 1280))
            self.assertEqual(d.point, OperatingPoint(1025, 1280))
            self.assertEqual(c.sweep.promoting, n == 5)
        self.assertAlmostEqual(c.last_comparison["pooled_gain_ghs"], 8)
        self.assertEqual(c.last_comparison["outcome"], "win")
        self.assertEqual(counted(c, 1025).point.frequency_mhz, 1030)
        self.assertTrue(counted(c, 1030).details["promoted"])
        self.assertEqual(c.champion, OperatingPoint(1030, 1280))
        self.assertEqual((c.pending_wins, self.pool(c)), (0, 0))

    def test_one_clear_gain_goes_straight_to_the_final_ascent(self):
        # One window scatters by 1% against the next. On December 27 a reading 1.6% down
        # discarded a won step. More than 2% down is still a loss.
        for down, adopted in ((0.01, True), (0.016, True), (0.025, False)):
            with self.subTest(down=down):
                c = self.route()
                clock_pair(c, 50)
                self.assertTrue(c.sweep.promoting)
                self.assertEqual(c.champion, OperatingPoint(1020, 1280))
                counted(c, 1025)
                before = c.reference_before
                counted(c, 1030, median_hashrate_ghs=before.median_hashrate_ghs * (1 - down),
                        mean_hashrate_ghs=before.mean_hashrate_ghs * (1 - down))
                self.assertEqual(c.champion.frequency_mhz, 1030 if adopted else 1020)

    def test_a_won_climb_still_finishes_when_errors_near_their_limit(self):
        # The rule for hopeless steps stops a comparison, not an ascent that already won.
        c = self.route()
        clock_pair(c, 50)
        self.assertTrue(c.sweep.promoting)
        self.assertEqual(counted(c, 1025, error_pct=0.45).point, OperatingPoint(1030, 1280))
        self.assertTrue(counted(c, 1030, error_pct=0.45).details["promoted"])

    def test_one_unlucky_comparison_no_longer_ends_a_paying_climb(self):
        for gains in ((-5, 44), (-10, 5, 40), (-5, 9, 15, 20, 20)):
            with self.subTest(gains=gains):
                c = self.route()
                for gain in gains:
                    self.assertFalse(c.sweep.promoting)
                    clock_pair(c, gain)
                self.assertTrue(c.sweep.promoting)

    def test_no_gain_or_a_loss_ends_the_climb(self):
        for gains in ((-40, -20), (-30, -30), (0, 0, 0, 0, 0), (2, 1, 3, 2, 1), (-20, 5, -30)):
            with self.subTest(gains=gains):
                c = self.route()
                for gain in gains:
                    self.assertEqual(c.challenger, OperatingPoint(1025, 1280))
                    clock_pair(c, gain)
                self.assertEqual(c.last_comparison["outcome"], "reject")
                self.assertEqual((c.pending_wins, self.pool(c)), (0, 0))
                self.assertEqual(c.champion, OperatingPoint(1020, 1280))

    def test_higher_median_cannot_hide_lost_work_or_a_weak_lower_tail(self):
        for changes, metric in ((dict(mean=-15), "median_gain"), (dict(tail=-45), "lower_tail")):
            with self.subTest(**changes):
                c = self.route()
                for _ in range(5):
                    clock_pair(c, 25, **changes)
                self.assertEqual(c.last_comparison["outcome"], "reject")
                self.assertEqual(c.last_comparison["failed_metric"], metric)
                self.assertEqual(c.champion, OperatingPoint(1020, 1280))

    def test_broken_counters_empty_the_set_and_count_as_a_single_comparison(self):
        for counters in (None, ShareCounters(1, 0, 0), ShareCounters(168, 1, 1)):
            with self.subTest(counters=counters):
                c = self.route()
                clock_pair(c, 5)
                self.assertEqual(self.pool(c), 1)
                clock_pair(c, 50, share_counts=counters)
                self.assertNotIn("clock_score", c.last_comparison)
                self.assertIn("shares", c.last_comparison["pool_skipped"])
                self.assertEqual((c.pending_wins, self.pool(c)), (1, 0))
                self.assertFalse(c.sweep.promoting)

    def test_interrupt_or_lost_headroom_discards_all_evidence(self):
        for interrupt in ("policy", "blocked", "current"):
            with self.subTest(interrupt):
                c = self.route()
                clock_pair(c, 5)
                if interrupt == "policy":
                    c.interrupt_search("policy change")
                elif interrupt == "blocked":
                    c.observe(sample(1025, 1280), can_optimize=False, runtime_max_frequency=1100)
                else:
                    counted(c, 1025, output_current_max_a=25.1)
                self.assertFalse(c.clock_evidence)
                self.assertEqual(c.pending_wins, 0)
                self.assertIsNone(c.shorter_target)
                self.assertEqual(c.champion, OperatingPoint(1020, 1280))

    def test_stale_share_discards_the_set_and_requires_a_clean_replacement(self):
        c = self.route()
        clock_pair(c, 5)
        self.assertEqual(self.pool(c), 1)
        d = counted(c, 1025, share_counts=ShareCounters(140, 1, 1), stale_delta=1, rejected_delta=1)
        self.assertFalse(d.changed)
        self.assertFalse(self.pool(c))
        self.assertEqual(c.stale_retry_point, OperatingPoint(1025, 1280))
        d = counted(c, 1025, share_counts=ShareCounters(168, 1, 1))
        self.assertIsNone(c.stale_retry_point)
        self.assertEqual(d.point, OperatingPoint(1030, 1280))
        self.assertEqual(c.pending_wins, 0)

    def test_evidence_for_another_clock_never_counts(self):
        c = self.route()
        clock_pair(c, 5)
        c.clock_evidence[0] = c.clock_evidence[0]._replace(point=OperatingPoint(1035, 1280), gain=500)
        clock_pair(c, 5)
        self.assertEqual((c.last_comparison["clock_comparisons"], self.pool(c)), (1, 1))
        self.assertFalse(c.sweep.promoting)

    def test_chip_caution_keeps_two_separate_wins(self):
        c = self.route()
        c.chip_caution = dict(frequency_mhz=1060, voltage_mv=1280)
        clock_pair(c, 50)
        self.assertNotIn("clock_score", c.last_comparison)
        self.assertEqual((c.pending_wins, c.sweep.promoting), (1, False))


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
