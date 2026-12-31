"""Candidate selection cannot supply evidence to a safety or confirmation gate."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hypertune import OperatingPoint as Point, ShareCounters, TunePhase
from performance import OperatingHistory
from rapid_ramp import proven_route
from tests.test_sustained_search import sample, tick, tuner


class LoadHistoryTests(unittest.TestCase):
    now = 1800000000

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.log = OperatingHistory(Path(temp.name) / "history.db", {}, self.now)
        self.addCleanup(self.log.close)

    def add(self, n, **changes):
        values = dict(output_current_max_a=24.9, output_current_a=24.7)
        o = sample(1025, **{**values, **changes})
        self.log.qualify(self.now + n * 180, o, eligible=False, high_load=True,
                         allow_checkpoint=True, uptime=8000)

    def test_heavy_runs_cannot_build_qualified_history_or_extend_a_streak(self):
        for i in range(2):
            self.log.qualify(self.now + i * 180, sample(1025), eligible=True,
                             allow_checkpoint=True, uptime=8000)
        self.assertEqual(self.log.streak, 2)
        for i in range(2, 5):
            self.add(i)
        self.assertFalse(self.log.last_qualified)
        self.assertEqual(self.log.streak, 0)
        self.assertIsNone(self.log.saved_checkpoint())
        self.assertEqual(self.log.db.execute("SELECT COUNT(*) FROM windows").fetchone()[0], 2)
        self.assertEqual(self.log.points[0]["peak_a"], 23.6)
        self.assertFalse(self.log.intake_matches)
        self.assertEqual(self.log.load_matches[(1025, 1200)][0], 24.9)
        c = tuner()
        c.rank_intake([], self.log.load_matches)
        self.assertFalse(c.intake_points)

    def test_reject_fault_missing_work_bad_readback_and_incomplete_window_are_excluded(self):
        for i, change in enumerate((dict(rejected_delta=1), dict(fault_active=True),
                                    dict(accepted_delta=0), dict(output_current_a=None),
                                    dict(actual_frequency_mhz=1000), dict(sample_count=34),
                                    dict(peak_power_w=None), dict(domain_hashrates_ghs=()))):
            self.add(i, **change)
        self.assertEqual(self.log.db.execute("SELECT COUNT(*) FROM load_observations").fetchone()[0], 0)

    def test_matching_load_is_local_to_setup_temperature_and_week(self):
        self.add(0)
        self.add(1)
        self.assertFalse(self.log.load_matches)
        self.add(2, median_hashrate_ghs=3500)
        self.assertEqual(self.log.load_matches[(1025, 1200)][2], 1025 * 2.04)
        for change in (dict(asic_temp_c=47), dict(vr_temp_c=58)):
            self.log._refresh_curve(self.now + 360, sample(1000, **change), None)
            self.assertFalse(self.log.load_matches)
        self.log.db.execute("UPDATE load_observations SET context='other' WHERE at=?", (self.now,))
        self.log._refresh_curve(self.now + 360, sample(1000), None)
        self.assertFalse(self.log.load_matches)
        self.log._prune(self.now + 8 * 86400)
        self.assertEqual(self.log.db.execute("SELECT COUNT(*) FROM load_observations").fetchone()[0], 0)

    def test_high_load_flag_always_excludes_checkpoint_and_recovery_history(self):
        for i in range(4):
            self.log.qualify(self.now + 180 * i, sample(1025), eligible=True, high_load=True,
                             allow_checkpoint=True, uptime=8000)
        self.assertFalse(self.log.last_qualified)
        self.assertIsNone(self.log.saved_checkpoint())
        self.assertFalse(self.log.points)
        self.assertFalse(self.log.intake_matches)

    def test_discount_only_reranks_independently_confirmed_points(self):
        c = tuner()
        choices = [dict(frequency_mhz=f, voltage_mv=1200, ghs=h, p10_ghs=h-25)
                   for f, h in ((1025, 2085), (1020, 2080))]
        fast, slow = (1025, 1200), (1020, 1200)
        c.rank_intake(choices, {slow: (24.6, 38, 2300, 2250)})
        self.assertEqual(c.intake_points, (fast, slow))
        for heavy in ((24.9, 38, 2090, 2070), (24.6, 39.9, 2090, 2070), (24.6, 38, 2070, 2020)):
            c.rank_intake(choices, {fast: heavy})
            self.assertEqual(c.intake_points, (slow, fast))
            c.confirmed_points = (fast,)
            self.assertEqual(c._preferred_span(c.champion, 25), 25)
            c.confirmed_points = (fast, slow)
            self.assertEqual(c._preferred_span(c.champion, 25), 20)
        self.assertEqual(tick(c, 1000).point, Point(1005, 1200))
        self.assertFalse(c.pending_wins)

    def test_warmer_intake_only_shortens_to_an_independently_confirmed_clock(self):
        c = tuner()
        for n in range(3):
            self.add(n, output_current_max_a=24.72)
        top, lower = (1025, 1200), (1020, 1200)
        c.confirmed_points = (top, lower)
        c.rank_intake([], self.log.load_matches)
        self.assertEqual(c._preferred_span(c.champion, 25), 25)
        self.log._refresh_curve(self.now + 360, sample(1000, asic_temp_c=45.6), None)
        c.rank_intake([], self.log.load_matches)
        self.assertEqual(c._preferred_span(c.champion, 25), 20)
        c.confirmed_points = (top,)
        self.assertEqual(c._preferred_span(c.champion, 25), 25)
        c.reset(c.champion, "recovery")
        self.assertFalse(c.retreat_points)

    def test_narrow_retreat_needs_independent_confirmation_and_a_matched_alternative(self):
        c = tuner()
        top, lower = (1010, 1200), (1005, 1200)
        heavy = {top: (24.9, 38, 2050, 2030)}
        c.confirmed_points = (top, lower)
        c.rank_intake([], heavy)
        self.assertEqual(c._preferred_span(c.champion, 10), 10)
        c.rank_intake([dict(frequency_mhz=1005, voltage_mv=1200, ghs=2045, p10_ghs=2020)], heavy)
        self.assertEqual(c._preferred_span(c.champion, 10), 5)
        c.confirmed_points = (lower,)
        self.assertEqual(c._preferred_span(c.champion, 10), 10)


class RouteWorkTests(unittest.TestCase):
    def plan(self, rates, targets, errors=None, barred=(), allowed=lambda a, b: True):
        return proven_route(Point(1000, 1200), {p: dict(ghs=h) for p, h in rates.items()},
                            targets, errors or {}, error_limit=1, allowed=allowed, barred=set(barred),
                            bounds=dict(boundary=1000, min_mv=1200, coarse=25, fine=5, mv=5))

    def test_equal_length_paths_prefer_more_work_before_arrival(self):
        clock, volts, end = Point(1005, 1200), Point(1000, 1205), Point(1005, 1205)
        rates = {clock: 2040, volts: 2000, end: 2050}
        self.assertEqual(self.plan(rates, [end])[1], clock)
        self.assertEqual(self.plan(rates, [end], {clock: .6})[1], volts)
        self.assertEqual(self.plan(rates, [end], barred=[clock])[1], volts)
        self.assertEqual(self.plan(rates, [end], allowed=lambda a, b: b != clock)[1], volts)

    def test_extra_dwell_and_setback_can_outweigh_a_small_target_gain(self):
        a, b, c = Point(1005, 1200), Point(1010, 1200), Point(1015, 1200)
        rates = {a: 2040, b: 1980, c: 2040.1}
        self.assertEqual(self.plan(rates, [a, c])[-1], a)
        rates[c] = 2041
        self.assertEqual(self.plan(rates, [a, c])[-1], c)
        self.assertEqual(self.plan(rates, [a, c], {b: .6})[-1], a)
        # A guarded delay at a working clock does not lose the entire
        # miner's output. A substantial sustained gain is still worthwhile.
        rates[c] = 2065
        self.assertEqual(self.plan(rates, [a, c], {b: .6})[-1], c)
        with self.assertRaises(ValueError):
            self.plan(rates, [c], barred=[b])


class UndervoltTests(unittest.TestCase):
    def start(self, c, **kwargs):
        c.phase = TunePhase.EFFICIENCY
        c.efficiency_voltage_exhausted = False
        c.maximum_champion, c.hashrate_floor_ghs = c.champion, 2000
        return tick(c, 1000, **kwargs)

    def miss(self, c, error=.45, gap=0, **kwargs):
        self.assertEqual(self.start(c, share_counts=ShareCounters(100, 0, 0)).point, Point(1000, 1195))
        self.assertEqual(tick(c, 1000, 1195, power_w=34.6, peak_power_w=35, stale_delta=0,
                              share_counts=ShareCounters(128, 0, 0), error_pct=error, **kwargs).point, c.champion)
        tick(c, 1000, share_counts=ShareCounters(156, gap, gap), stale_delta=0)

    def test_no_clock_headroom_defers_only_once_without_winning(self):
        c = tuner()
        self.miss(c)
        d = self.start(c)
        self.assertFalse(d.changed)
        self.assertIn("Skipping one repeat", d.reason)
        self.assertEqual(c.phase, TunePhase.EFFICIENCY_CONFIRM)
        self.assertEqual(c.confirm_windows, 0)
        self.assertFalse(c._trial_misses)
        self.assertEqual(self.start(c).point, Point(1000, 1195))

    def test_counter_gap_disqualifies_prediction(self):
        c = tuner()
        self.miss(c, gap=1)
        self.assertEqual(self.start(c).point, Point(1000, 1195))

    def test_current_forecast_can_prevent_only_the_optional_repeat(self):
        c = tuner()
        self.miss(c, error=.25)
        c.current_forecast.points[1005, 1195] = c.output_current_policy.warning_a
        self.assertFalse(self.start(c).changed)
        self.assertEqual(c.champion, Point(1000, 1200))
        self.assertEqual(c.phase, TunePhase.EFFICIENCY_CONFIRM)

    def test_viable_clock_is_retested_unless_a_learned_floor_blocks_it(self):
        for floor in (False, True):
            c = tuner()
            self.miss(c, error=.25)
            if floor:
                c.learned_voltage_floors = ((1005, 1200),)
            self.assertEqual(self.start(c).changed, not floor)

    def test_temperature_change_reset_and_expiry_restore_normal_search(self):
        for change in (dict(asic_temp_c=47), dict(vr_temp_c=54), {}, None):
            c = tuner()
            with patch("hypertune.time.monotonic", return_value=100):
                self.miss(c)
            if change is None:
                c.reset(c.champion, "recovery")
            with patch("hypertune.time.monotonic", return_value=21700 if change == {} else 105):
                self.assertEqual(self.start(c, **(change or {})).point, Point(1000, 1195))
