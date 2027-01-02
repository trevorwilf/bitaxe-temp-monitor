"""One bounded replacement for verified stale shares on a sustained 601 climb."""
import unittest

import autotune
from hypertune import OperatingPoint, ShareCounters, TrialRole, TunePhase
from tests.test_sustained_search import sample, tick, tuner
from tests.test_small_gains import narrow_route


def counters(accepted, rejected, reasons):
    return autotune._share_counters(dict(sharesAccepted=accepted, sharesRejected=rejected,
                                         sharesRejectedReasons=reasons))


def raw_window(increment="Stale"):
    rows = []
    for i in range(36):
        # Earlier rejected shares must not be mistaken for the new one.
        reasons = [dict(message="Stale", count=3), dict(message="Duplicate", count=1)]
        if i >= 18:
            reasons.append(dict(message=increment, count=1))
        rejected = 4 + int(i >= 18)
        rows.append(dict(ts=5*i, temp=45, asic_temp=45, vr_temp=50, power=35, input_voltage_mv=5200,
                         hash_rate=2040, frequency=1000, core_voltage=1200, domains=[510]*4,
                         output_current_a=23, expected_hashrate=2040, error_pct=0.1,
                         shares_accepted=i, shares_rejected=rejected, share_counts=counters(i, rejected, reasons)))
    return rows


def window(rows):
    stats = autotune._summarize_observation(rows)
    stats.update(window_duration_seconds=180, window_kind="qualification")
    return autotune._build_tuning_observation(stats, 1000, 1200)


class ShareReasonTests(unittest.TestCase):
    def test_only_increment_in_exact_stale_count_is_a_stale_share(self):
        for name, expected in (("Stale", 1), (" stale ", 1), ("Duplicate", 0),
                               ("Invalid", 0), ("not stale", 0), ("Stale job?", 0)):
            with self.subTest(reason=name):
                o = window(raw_window(name))
                self.assertEqual(o.accepted_delta, 35)
                self.assertEqual(o.rejected_delta, 1)
                self.assertEqual(o.stale_delta, expected)
                self.assertEqual(o.share_counts, ShareCounters(35, 5, 3 + expected))
                self.assertEqual(o.as_dict()["stale_delta"], expected)
                self.assertNotIn("Duplicate", str(o.as_dict()))
                self.assertAlmostEqual(o.error_pct, 0.1)

    def test_missing_ambiguous_or_inconsistent_types_cannot_grant_a_retry(self):
        self.assertEqual(counters(1, 0, []), ShareCounters(1, 0, 0))
        for reasons in (None, "Stale", {}, [], [1], [{}], [dict(message="", count=1)],
                        [dict(message="Stale", count=True)], [dict(message="Stale", count=-1)],
                        [dict(message="Stale", count=2)], [dict(message="Stale", count="1")],
                        [dict(message="Stale", count=1.1)], [dict(message=None, count=1)]):
            self.assertIsNone(counters(4, 1, reasons))
        for bad in (None, False, -1, "1", 1.1):
            self.assertIsNone(counters(bad, 1, [dict(message="Stale", count=1)]))
            self.assertIsNone(counters(1, bad, [dict(message="Stale", count=1)]))

    def test_mid_window_gaps_and_counter_resets_fail_closed(self):
        for point in (None, ShareCounters(1, 4, 3), ShareCounters(20, 2, 2),
                      ShareCounters(20, 5, 3), ShareCounters(20, 5, 5)):
            rows = raw_window()
            rows[20]["share_counts"] = point
            if point:
                rows[20].update(shares_accepted=point.accepted, shares_rejected=point.rejected)
            o = window(rows)
            self.assertIsNone(o.stale_delta)
            self.assertIsNone(o.share_counts)
            self.assertEqual(o.rejected_delta, 1)

    def test_stale_counter_cannot_span_missing_or_reversed_poll_times(self):
        for ts in (None, 95, 94, 109):
            rows = raw_window()
            rows[20]["ts"] = ts
            self.assertEqual(autotune._window_share_counters(rows), (None, None))


def fresh(c, f, v=1200, *, stale=False, **changes):
    """A full 28-accept window. Advance the simulated AxeOS counters once per call."""
    c.test_accepted = getattr(c, "test_accepted", 0) + 28
    c.test_rejected = getattr(c, "test_rejected", 0) + int(stale)
    fields = dict(rejected_delta=int(stale), stale_delta=int(stale),
                  share_counts=ShareCounters(c.test_accepted, c.test_rejected, c.test_rejected))
    return tick(c, f, v, **{**fields, **changes})


def voltage_trial():
    c = tuner()
    # The two-comparison route, as under cooling pressure or chip caution.
    c._provisional_voltage = lambda *_: False
    c.learned_voltage_floors = ((1005, 1205),)
    fresh(c, 1000)
    fresh(c, 1000, 1205)
    fresh(c, 1000)
    assert c.pending_wins == 1 and c.challenger == OperatingPoint(1000, 1205)
    return c


class HoldReplacementTests(unittest.TestCase):
    def holding(self, windows=3):
        c = tuner()
        c.phase, c.maximum_champion = TunePhase.HOLD, c.champion
        for _ in range(windows):
            fresh(c, 1000)
        self.assertEqual(c.recheck_windows, windows)
        return c

    def test_hold_audit_distinguishes_one_reject_from_a_repeat(self):
        for windows, prior_stale, rejects, expected in (
                (0, False, 1, "single_reject"),
                (0, False, 2, "repeated_reject"),
                (3, True, 1, "repeated_reject")):
            with self.subTest(windows=windows, prior_stale=prior_stale, rejects=rejects):
                c = self.holding(windows)
                if prior_stale:
                    fresh(c, 1000, stale=True)
                self.assertFalse(fresh(c, 1000, stale=rejects).changed)
                self.assertEqual(c.recheck_windows, 0)
                self.assertEqual(c.audit[-1], ("replacement_failed", c.champion,
                                               dict(scope="hold", rejects=rejects, cause=expected)))

    def test_discard_one_stale_then_require_the_missing_clean_window(self):
        c = self.holding(5)
        visits = c._profile(c.champion).visits
        self.assertFalse(fresh(c, 1000, stale=True).changed)
        self.assertEqual(c.recheck_windows, 5)
        self.assertTrue(c.status()["sustained_search"]["hold_replacement_pending"])
        self.assertEqual(c._profile(c.champion).visits, visits)
        self.assertEqual(fresh(c, 1000).point, OperatingPoint(1005, 1200))
        self.assertFalse(c.status()["sustained_search"]["hold_replacement_pending"])
        self.assertEqual(c.pending_wins, 0)

    def test_timing_warning_hold_still_requires_a_separate_voltage_test(self):
        c = self.holding(5)
        self.assertFalse(fresh(c, 1000, stale=True, error_pct=0.624).changed)
        self.assertEqual(c.recheck_windows, 5)
        self.assertEqual(fresh(c, 1000, error_pct=0.51).point, OperatingPoint(1000, 1205))
        self.assertEqual(c.challenger_kind, "max_voltage")

    def test_hold_rejects_require_exact_continuous_counters_and_healthy_data(self):
        for invalid in (dict(stale_delta=None), dict(rejected_delta=2), dict(share_counts=None),
                        dict(share_counts=ShareCounters(50, 1, 1)), dict(accepted_delta=0),
                        dict(share_counts=ShareCounters(112, 2, 1)), dict(error_pct=1.1),
                        dict(fault_active=True), dict(output_current_max_a=25), dict(peak_power_w=40),
                        dict(collapsed_domain_indexes=(1,)), dict(window_kind="diagnostic")):
            for replacement in (False, True):
                with self.subTest(invalid=invalid, replacement=replacement):
                    c = self.holding()
                    if replacement:
                        fresh(c, 1000, stale=True)
                    self.assertFalse(fresh(c, 1000, stale=not replacement, **invalid).changed)
                    self.assertEqual(c.recheck_windows, 0)
                    self.assertFalse(c.status()["sustained_search"]["hold_replacement_pending"])

    def test_second_stale_or_interruption_discards_the_saved_wait(self):
        c = self.holding()
        fresh(c, 1000, stale=True, stale_delta=0)
        self.assertEqual(c.recheck_windows, 0)
        for between in (0, 1):
            c = self.holding()
            fresh(c, 1000, stale=True)
            if between:
                fresh(c, 1000)
            self.assertFalse(fresh(c, 1000, stale=True).changed)
            self.assertEqual(c.recheck_windows, 0)
        c = self.holding()
        fresh(c, 1000, stale=True)
        c.observe(sample(1000), can_optimize=False)
        self.assertEqual(c.recheck_windows, 0)
        fresh(c, 1000)
        self.assertEqual(c.recheck_windows, 1)


class StaleRetryTests(unittest.TestCase):
    def test_actual_voltage_comparison_preserves_one_clean_win_on_either_leg(self):
        for leg in ("candidate", "return"):
            with self.subTest(leg=leg):
                c = voltage_trial()
                if leg == "return":
                    fresh(c, 1000, 1205)
                v = 1205 if leg == "candidate" else 1200
                point = OperatingPoint(1000, v)
                trial_id, role = c.active_trial_id, c.role
                count = c.profiles[point].visits
                result = fresh(c, 1000, v, stale=True)
                self.assertFalse(result.changed)
                self.assertIn("stale share", result.reason)
                self.assertIsNone(result.point)
                self.assertEqual(c.active_trial_id, trial_id)
                self.assertEqual(c.role, role)
                self.assertEqual(c.pending_wins, 1)
                self.assertEqual(c.profiles[point].visits, count)
                self.assertEqual(c.status()["sustained_search"]["stale_retry"], point.as_dict())
                if leg == "candidate":
                    self.assertEqual(fresh(c, 1000, 1205).point, c.champion)
                result = fresh(c, 1000)
                self.assertTrue(result.details["promoted"])
                self.assertEqual(c.champion, OperatingPoint(1000, 1205))
                self.assertIsNone(c.stale_retry_counts)
                self.assertIsNone(c.status()["sustained_search"]["stale_retry"])
                self.assertEqual(fresh(c, 1000, 1205).point, OperatingPoint(1005, 1205))

    def test_clock_steps_and_final_verification_must_be_measured_again(self):
        # A stale share in the first ascent leaves it one ordinary win of two.
        # Without one, the first ascent settles the set and the second verifies it.
        for step in (1005, 1015, 1025):
            for attempt, visits, wins in ((1, 3, 0), (2, 2, 2)):
                with self.subTest(step=step, attempt=attempt):
                    c = tuner()
                    fresh(c, 1000)
                    for visit in range(1, visits + 1):
                        for f in range(1005, 1030, 5):
                            if visit == attempt and f == step:
                                d = fresh(c, f, stale=True)
                                self.assertFalse(d.changed)
                                self.assertEqual(c.pending_wins, wins)
                                self.assertEqual(c.champion.frequency_mhz, 1000)
                                self.assertEqual(c.challenger.frequency_mhz, f)
                                self.assertEqual(c.sweep.previous_clock, f-5)
                            d = fresh(c, f)
                        if visit < visits:
                            self.assertEqual(d.point, c.champion)
                            fresh(c, 1000)
                            self.assertEqual(c.sweep.promoting, visit == visits - 1)
                    self.assertTrue(d.details["promoted"])
                    self.assertEqual(c.champion.frequency_mhz, 1025)
                    self.assertIsNone(c.stale_retry_counts)

    def test_clock_return_repeats_at_baseline_without_counting_a_win(self):
        c = tuner()
        fresh(c, 1000)
        for f in range(1005, 1030, 5):
            fresh(c, f)
        candidate = c.challenger_observation
        self.assertFalse(fresh(c, 1000, stale=True).changed)
        self.assertEqual(c.pending_wins, 0)
        self.assertIs(c.challenger_observation, candidate)
        self.assertEqual(c.role, TrialRole.RETURN)
        self.assertEqual(fresh(c, 1000).point.frequency_mhz, 1005)
        self.assertEqual(c.pending_wins, 1)

    def test_second_reject_invalidates_all_wins_even_between_windows(self):
        for changes in (dict(stale=True), dict(rejected_delta=1, stale_delta=0),
                        dict(share_counts=ShareCounters(300, 2, 2)),
                        dict(share_counts=ShareCounters(300, 0, 0)),
                        dict(share_counts=ShareCounters(40, 1, 1)),
                        dict(share_counts=None), dict(stale_delta=None), dict(accepted_delta=0)):
            with self.subTest(**changes):
                c = voltage_trial()
                fresh(c, 1000, 1205, stale=True)
                d = fresh(c, 1000, 1205, **changes)
                self.assertEqual(d.point, OperatingPoint(1000, 1200))
                self.assertFalse(c.pending_wins)
                self.assertIsNone(c.challenger)
                self.assertIsNone(c.stale_retry_counts)

    def test_budget_is_shared_across_windows_and_confirmations(self):
        c = tuner()
        fresh(c, 1000)
        self.assertFalse(fresh(c, 1005, stale=True).changed)
        for f in range(1005, 1030, 5):
            fresh(c, f)
        fresh(c, 1000)
        self.assertEqual(c.pending_wins, 1)
        fresh(c, 1005)
        self.assertEqual(fresh(c, 1010, stale=True).point, c.champion)
        self.assertFalse(c.pending_wins)
        self.assertIsNone(c.pending_retest)
        self.assertIsNone(c.stale_retry_counts)

    def test_weak_performance_real_601_return_is_not_retried(self):
        # Dec 20, 13:43–13:50 MST. The single stale coincided with a 38 GH/s
        # lower-tail loss, more than twice the noise allowance.
        c = voltage_trial()
        c.reference_before.p10_hashrate_ghs = 1990
        fresh(c, 1000, 1205, p10_hashrate_ghs=1952)
        result = fresh(c, 1000, stale=True, p10_hashrate_ghs=1990)
        self.assertIsNone(c.stale_retry_point)
        self.assertFalse(c.pending_wins)
        self.assertFalse(result.changed)
        self.assertEqual(c.phase, TunePhase.MAX_CONFIRM)

    def test_no_retry_on_other_rejects_or_unhealthy_measurements(self):
        failures = (dict(stale_delta=None), dict(stale_delta=0), dict(share_counts=None),
                    dict(rejected_delta=2), dict(accepted_delta=0), dict(mining_paused=True),
                    dict(fault_active=True), dict(peak_power_w=40), dict(valid=False),
                    dict(power_w=38.9, peak_power_w=39), dict(min_input_voltage_mv=4200),
                    dict(asic_temp_c=69), dict(vr_temp_c=90), dict(error_pct=0.6),
                    dict(domain_hashrates_ghs=(500,500,0,500)), dict(collapsed_domain_indexes=(0,)),
                    dict(asic_telemetry_complete=False), dict(mean_hashrate_ghs=1900),
                    dict(p10_hashrate_ghs=1910), dict(median_hashrate_ghs=1960),
                    dict(window_duration_seconds=119), dict(actual_voltage_mv=1200))
        for failure in failures:
            with self.subTest(**failure):
                c = voltage_trial()
                result = fresh(c, 1000, 1205, stale=True, **failure)
                self.assertIsNone(c.stale_retry_point)
                self.assertEqual(result.point, c.champion)

    def test_weak_replacement_never_advances_the_sweep(self):
        for change in (dict(fault_active=True), dict(mining_paused=True), dict(rejected_delta=1),
                       dict(accepted_delta=0), dict(error_pct=.6), dict(output_current_max_a=25.5),
                       dict(peak_power_w=40), dict(cap=1000), dict(target=2030),
                       dict(mean_hashrate_ghs=1900), dict(p10_hashrate_ghs=1800),
                       dict(actual_frequency_mhz=1000), dict(asic_telemetry_complete=False)):
            with self.subTest(**change):
                c = tuner()
                fresh(c, 1000)
                fresh(c, 1005, stale=True)
                decision = fresh(c, 1005, **change)
                self.assertEqual(decision.point, OperatingPoint(1000, 1200))
                self.assertIsNone(c.stale_retry_counts)
                self.assertIsNone(c.challenger)

    def test_missing_or_discontinuous_counters_before_the_stale_fail_closed(self):
        for change in (dict(share_counts=ShareCounters(112, 2, 2)),
                       dict(share_counts=ShareCounters(112, 2, 1)),
                       dict(share_counts=ShareCounters(30, 1, 1)), {}):
            c = voltage_trial()
            if not change:
                c.reference_before.share_counts = None
            result = fresh(c, 1000, 1205, stale=True, **change)
            self.assertEqual(result.point, c.champion)
            self.assertIsNone(c.stale_retry_point)

    def test_stale_cannot_delay_a_changed_cap_or_missing_readback(self):
        for limitation in (dict(cap=1000), dict(target=2040), dict(actual_voltage_mv=1200)):
            c = voltage_trial()
            d = fresh(c, 1000, 1205, stale=True, **limitation)
            self.assertEqual(d.point, c.champion)
            self.assertIsNone(c.stale_retry_point)

    def test_raw_axeos_counts_drive_an_actual_replacement(self):
        def measure(f, offset, stale):
            rows = raw_window()
            for i, row in enumerate(rows):
                rejected = int(stale or offset >= 72)
                if stale and i < 18:
                    rejected = 0
                reported = [dict(message="Stale", count=rejected)] if rejected else []
                row.update(frequency=f, hash_rate=f*2.04, expected_hashrate=f*2.04,
                           shares_accepted=offset+i, shares_rejected=rejected,
                           share_counts=counters(offset+i, rejected, reported))
            stats = autotune._summarize_observation(rows)
            stats.update(window_duration_seconds=180, window_kind="qualification")
            return autotune._build_tuning_observation(stats, f, 1200)
        c = tuner()
        self.assertEqual(c.observe(measure(1000, 0, False), can_optimize=True).point.frequency_mhz, 1005)
        repeat = c.observe(measure(1005, 36, True), can_optimize=True)
        self.assertFalse(repeat.changed)
        self.assertEqual(c.stale_retry_point, OperatingPoint(1005, 1200))
        next_step = c.observe(measure(1005, 72, False), can_optimize=True)
        self.assertEqual(next_step.point, OperatingPoint(1010, 1200))
        self.assertIsNone(c.stale_retry_point)

    def test_wider_trial_must_still_be_reachable(self):
        c = narrow_route(rechecking=True)
        fresh(c, 1020, 1280)
        self.assertFalse(fresh(c, 1020, 1285, stale=True).changed)
        c.verified_voltage_floors = ()
        d = fresh(c, 1020, 1285)
        self.assertEqual(d.point, OperatingPoint(1020, 1280))
        self.assertIsNone(c.voltage_target_mhz)
        self.assertIsNone(c.stale_retry_point)

    def test_no_carry_over_after_interruption_or_diagnostic(self):
        for gap in ("diagnostic", "disabled", "recovery", "reset", "interrupt", "policy"):
            with self.subTest(gap=gap):
                c = voltage_trial()
                fresh(c, 1000, 1205, stale=True)
                if gap == "reset":
                    c.reset(c.champion, gap)
                elif gap == "interrupt":
                    c.interrupt_search(gap)
                else:
                    c.policy.enabled = gap != "disabled"
                    c.policy.sustained_search_enabled = gap != "policy"
                    o = sample(1000, 1205, window_kind="diagnostic" if gap == "diagnostic" else "qualification")
                    self.assertFalse(c.observe(o, can_optimize=gap != "recovery").changed)
                self.assertIsNone(c.stale_retry_counts)
                self.assertIsNone(c.stale_retry_point)
                self.assertFalse(c.pending_wins)
                self.assertIsNone(c.challenger)

    def test_no_retry_for_ordinary_search_or_unidentified_rejections(self):
        c = tuner(sustained_search_enabled=False)
        fresh(c, 1000)
        self.assertEqual(fresh(c, c.challenger.frequency_mhz, stale=True).point, c.champion)
        self.assertIsNone(c.stale_retry_point)
        for fields in (dict(rejected_delta=1), dict(rejected_delta=1, stale_delta=0),
                       dict(rejected_delta=2, stale_delta=1)):
            c = tuner()
            tick(c, 1000)
            result = tick(c, 1005, **fields)
            self.assertEqual(result.point, c.champion)
            self.assertIsNone(c.stale_retry_counts)
