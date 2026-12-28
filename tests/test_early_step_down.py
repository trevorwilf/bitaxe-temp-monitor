"""A slow rise in load costs one small step instead of the load guard's 25 MHz cut."""

import unittest

import autotune
from hypertune import (EASE_CURRENT_A, EASE_POWER_W, REGAIN_ERROR_SHARE, SPARE_ERROR_SHARE, SPARE_ERROR_WINDOWS, TRADE_ERROR_SHARE,
                       OperatingPoint, TrialRole, TunePhase)
from tests.test_sustained_search import tick, tuner

TESTED = OperatingPoint(1020, 1280)
LOWER = OperatingPoint(1015, 1280)
UNDERVOLT = OperatingPoint(1020, 1275)
# The fixture's budget is 40 W and its current warning is 25 A.
LOADED = dict(power_w=39.7, peak_power_w=39.8)
# At 0.2% errors the clock has no voltage to spare, so the clock goes down.
NEAR = dict(LOADED, error_pct=0.2)
# Too much load for another 5 MHz, but not yet close enough to step down.
BLOCKED = dict(power_w=39.4, peak_power_w=39.5, error_pct=0.02)


def settled(phase=TunePhase.HOLD):
    c = tuner()
    c.reset(TESTED, "tested point")
    c.phase = phase
    c.maximum_champion = TESTED
    return c


def eased():
    c = settled()
    assert tick(c, 1020, 1280, **NEAR).point == LOWER
    return c


class StepDownTests(unittest.TestCase):
    def test_power_or_current_near_its_limit_steps_down_once(self):
        for phase in (TunePhase.HOLD, TunePhase.MAXIMIZE):
            for load in (NEAR, dict(peak_power_w=40 - EASE_POWER_W),
                         dict(output_current_max_a=25 - EASE_CURRENT_A + 0.001)):
                with self.subTest(phase=phase, **load):
                    c = settled(phase)
                    d = tick(c, 1020, 1280, **{"error_pct": 0.2, **load})
                    self.assertTrue(d.changed)
                    self.assertEqual((d.point, c.champion, c.role), (LOWER, LOWER, TrialRole.CHAMPION))
                    self.assertEqual(c.eased_from, TESTED)
                    self.assertEqual(c.status()["sustained_search"]["eased_from"], TESTED.as_dict())
                    self.assertEqual(c.audit[-1][0], "load_eased")

    def test_ordinary_load_is_left_alone(self):
        c = settled()
        d = tick(c, 1020, 1280, power_w=39.5, peak_power_w=39.7, output_current_max_a=24.8)
        self.assertFalse(d.changed)
        self.assertEqual(c.champion, TESTED)
        self.assertIsNone(c.eased_from)

    def test_repeated_rises_keep_the_first_tested_point(self):
        c = eased()
        self.assertEqual(tick(c, 1015, 1280, **NEAR).point, OperatingPoint(1010, 1280))
        self.assertEqual(c.eased_from, TESTED)

    def test_an_untested_voltage_step_goes_back_to_its_origin(self):
        c = settled(TunePhase.MAXIMIZE)
        origin, c.champion = TESTED, OperatingPoint(1020, 1285)
        c.voltage_bridge_origin = origin
        self.assertEqual(tick(c, 1020, 1285, **NEAR).point, origin)
        self.assertEqual(c.champion, origin)
        self.assertIsNone(c.eased_from)

    def test_low_errors_give_up_voltage_and_keep_the_clock(self):
        c = settled()
        d = tick(c, 1020, 1280, error_pct=SPARE_ERROR_SHARE, **LOADED)
        self.assertEqual((d.point, c.champion, c.role), (UNDERVOLT, UNDERVOLT, TrialRole.CHAMPION))
        name, point, details = c.audit[-1]
        self.assertEqual((name, point, details["from_mhz"], details["from_mv"]), ("load_eased", UNDERVOLT, 1020, 1280))
        # The clock never dropped, so nothing is waiting to be restored.
        tick(c, 1020, 1275)
        self.assertIsNone(c.eased_from)

    def test_a_second_rise_takes_the_clock_once_errors_have_grown(self):
        c = settled()
        tick(c, 1020, 1280, error_pct=0.05, **LOADED)
        self.assertEqual(tick(c, 1020, 1275, **NEAR).point, OperatingPoint(1015, 1275))
        self.assertEqual(c.eased_from, UNDERVOLT)

    def test_voltage_is_kept_when_errors_a_floor_or_a_weak_clock_need_it(self):
        def floor(c): c.learned_voltage_floors = ((1000, 1280),)
        def minimum(c): c.min_voltage = 1280
        def weak(c): c.chip_caution = {"frequency_mhz": 1015, "voltage_mv": 1275}
        for name, setup, error in (("errors", lambda c: None, SPARE_ERROR_SHARE + 0.001), ("unknown", lambda c: None, None),
                                   ("learned floor", floor, 0.02), ("minimum", minimum, 0.02), ("weak clock", weak, 0.02)):
            with self.subTest(name):
                c = settled()
                setup(c)
                self.assertEqual(tick(c, 1020, 1280, error_pct=error, **LOADED).point, LOWER)

    def test_one_clean_window_does_not_hide_earlier_errors(self):
        c = settled()
        for _ in range(2):
            tick(c, 1020, 1280, error_pct=1.6 * SPARE_ERROR_SHARE)
        self.assertEqual(tick(c, 1020, 1280, error_pct=0.01, **LOADED).point, LOWER)

    def test_never_below_the_configured_minimum(self):
        c = settled()
        c.min_frequency = 1020
        self.assertFalse(tick(c, 1020, 1280, **NEAR).changed)
        self.assertEqual(c.champion, TESTED)

    def test_the_governor_and_ordinary_tuners_are_unaffected(self):
        c = settled()
        d = tick(c, 1020, 1280, output_current_max_a=25.1)
        self.assertFalse(d.changed)  # At the warning, the load guard decides.
        c = settled()
        c.policy.sustained_search_enabled = False
        self.assertFalse(tick(c, 1020, 1280, **NEAR).changed)
        self.assertIsNone(c.eased_from)


class TradeTests(unittest.TestCase):
    def hold(self, c, windows=SPARE_ERROR_WINDOWS, **changes):
        for _ in range(windows):
            d = tick(c, 1020, 1280, **{**BLOCKED, **changes})
        return d

    def test_a_loaded_hold_with_low_errors_gives_up_voltage_for_the_next_clock(self):
        for phase in (TunePhase.HOLD, TunePhase.EFFICIENCY):
            with self.subTest(phase=phase):
                c = settled()
                self.assertFalse(self.hold(c, SPARE_ERROR_WINDOWS - 1).changed)
                c.phase = phase
                d = self.hold(c, 1)
                self.assertEqual((d.point, c.champion, c.role, c.phase),
                                 (UNDERVOLT, UNDERVOLT, TrialRole.CHAMPION, TunePhase.MAXIMIZE))
                self.assertEqual(c.audit[-1][0], "voltage_traded")
                # With the power that freed, the ordinary comparison tries the next clock.
                self.assertGreater(tick(c, 1020, 1275, error_pct=0.1).point.frequency_mhz, 1020)

    def test_voltage_stays_while_a_clock_fits_or_errors_need_it(self):
        for name, changes in (("errors", dict(error_pct=TRADE_ERROR_SHARE + 0.001)), ("unknown errors", dict(error_pct=None)),
                              ("reject", dict(rejected_delta=1))):
            with self.subTest(name):
                c = settled()
                self.hold(c, 6, **changes)
                self.assertGreaterEqual(c.champion.voltage_mv, 1280)
                self.assertNotIn("voltage_traded", [a[0] for a in c.audit])
        c = settled()
        self.hold(c, 2)
        tick(c, 1020, 1280, error_pct=0.02)  # One window with room for the next clock.
        self.assertFalse(self.hold(c, 2).changed)
        self.assertEqual(c.champion, TESTED)

    def test_clock_target_and_open_work_block_the_trade(self):
        for name, kw, setup in (("clock cap", dict(cap=1020), lambda c: None), ("target", dict(target=2000), lambda c: None),
                                ("maximum not confirmed", {}, lambda c: setattr(c, "phase", TunePhase.MAX_CONFIRM)),
                                ("not opted in", {}, lambda c: setattr(c.policy, "sustained_search_enabled", False))):
            with self.subTest(name):
                c = settled()
                self.hold(c, 2, **kw)
                c.phase = TunePhase.HOLD
                setup(c)
                self.hold(c, 1, **kw)
                self.assertNotIn("voltage_traded", [a[0] for a in c.audit])

    def test_it_ends_once_errors_reach_the_share(self):
        c = settled()
        self.hold(c)
        for _ in range(8):  # The new voltage has four times the errors and no room above it.
            c.phase, c.role, c.champion = TunePhase.HOLD, TrialRole.CHAMPION, UNDERVOLT
            tick(c, 1020, 1275, **{**BLOCKED, "error_pct": TRADE_ERROR_SHARE + 0.02})
        self.assertEqual(sum(a[0] == "voltage_traded" for a in c.audit), 1)


class BlockedReturnTests(unittest.TestCase):
    """The write check keeps 0.25 A and 0.5 W free, so a lower voltage can be a one-way step."""

    # After the drop the current is only a little lower. The way back needs 25.05 A of the 25 A allowed.
    BLOCKED = dict(output_current_max_a=24.7)

    def at_lower_voltage(self, role=TrialRole.CHALLENGER):
        c = settled(TunePhase.EFFICIENCY)
        c.role, c.challenger, c.challenger_kind = role, UNDERVOLT, "eff_voltage"
        return c

    def test_the_lower_voltage_test_needs_room_to_return(self):
        for load, starts in ((dict(output_current_max_a=24.7), True), (dict(output_current_max_a=24.76), False),
                             (dict(output_current_max_a=24.7, output_current_slope_a_per_min=0.1), False),
                             (dict(power_w=39.4, peak_power_w=39.48), True), (dict(power_w=39.4, peak_power_w=39.51), False)):
            with self.subTest(**load):
                c = settled(TunePhase.EFFICIENCY)
                c.efficiency_voltage_exhausted = False
                c.policy.voltage_probe_max_power_fraction = 1.0
                d = tick(c, 1020, 1280, error_pct=0.1, **load)
                self.assertEqual(d.point, UNDERVOLT if starts else None)
                self.assertEqual(c.phase, TunePhase.EFFICIENCY if starts else TunePhase.EFFICIENCY_CONFIRM)
                self.assertEqual(c.champion, TESTED)

    def test_a_lower_voltage_test_that_errors_must_fail_is_not_started(self):
        for errors, starts in (((0.1, 0.1, 0.1), True), ((0.12, 0.12, 0.12), True), ((0.4, 0.4, 0.1), False),
                               ((0.13, 0.13, 0.13), False), ((0.1, 0.1, None), False)):
            with self.subTest(errors=errors):
                c = settled()
                for error in errors[:2]:  # As on December 28, load leaves no room for more voltage.
                    tick(c, 1020, 1280, error_pct=error, output_current_max_a=24.7)
                c.phase, c.role, c.efficiency_voltage_exhausted = TunePhase.EFFICIENCY, TrialRole.CHAMPION, False
                d = tick(c, 1020, 1280, error_pct=errors[2], output_current_max_a=24.7)
                self.assertEqual(d.point, UNDERVOLT if starts else None)
                self.assertEqual(c.champion, TESTED)

    def test_the_write_check_refuses_what_the_tuner_gives_up(self):
        info = dict(frequency=1020, coreVoltage=1275, coreVoltageActual=1270, actualFrequency=1020, hashRate=2000,
                    temp=55, vrTemp=65, power=39, isUsingFallbackStratum=0)
        for amps, refused in ((24.7, True), (24.5, False)):
            with self.subTest(amps):
                c = self.at_lower_voltage()
                denial = autotune._upward_write_denial(
                    dict(info, current=amps * 1000), 1280, 1020, c.output_current_policy,
                    {"current_forecast": c.current_forecast, "window_peak_a": amps, "current_slope": 0})
                self.assertEqual("lacks headroom" in (denial or ""), refused, denial)
                d = tick(c, 1020, 1275, error_pct=0.8, output_current_max_a=amps)
                self.assertEqual(d.point, OperatingPoint(1015, 1275) if refused else TESTED)

    def test_a_failed_voltage_costs_one_clock_step_when_the_return_is_blocked(self):
        # A refused write leaves the champion role with the miner still at the lower voltage.
        for role in (TrialRole.CHALLENGER, TrialRole.RETURN, TrialRole.CHAMPION):
            with self.subTest(role):
                c = self.at_lower_voltage(role)
                d = tick(c, 1020, 1275, error_pct=0.8, **self.BLOCKED)
                lower = OperatingPoint(1015, 1275)
                self.assertEqual((d.point, c.champion, c.role, c.phase),
                                 (lower, lower, TrialRole.CHAMPION, TunePhase.MAXIMIZE))
                self.assertEqual(c.eased_from, TESTED)
                self.assertEqual(c.audit[-1][:2], ("return_blocked", lower))

    def test_a_clean_lower_voltage_is_kept(self):
        for role in (TrialRole.CHALLENGER, TrialRole.RETURN, TrialRole.CHAMPION):
            with self.subTest(role):
                c = self.at_lower_voltage(role)
                d = tick(c, 1020, 1275, error_pct=0.3, **self.BLOCKED)
                self.assertFalse(d.changed)
                self.assertEqual((c.champion, c.eased_from), (UNDERVOLT, None))
                self.assertFalse(tick(c, 1020, 1275, error_pct=0.3, **self.BLOCKED).changed)

    def test_the_ordinary_return_is_unchanged(self):
        for role in (TrialRole.CHALLENGER, TrialRole.RETURN, TrialRole.CHAMPION):
            with self.subTest(role):
                c = self.at_lower_voltage(role)
                self.assertEqual(tick(c, 1020, 1275, error_pct=0.8).point, TESTED)
                self.assertEqual(c.champion, TESTED)

    def test_other_mismatches_and_the_minimum_clock_still_ask_for_the_tested_point(self):
        c = self.at_lower_voltage(TrialRole.CHAMPION)
        self.assertEqual(tick(c, 1015, 1280, **self.BLOCKED).point, TESTED)
        c = self.at_lower_voltage(TrialRole.CHAMPION)
        c.min_frequency = 1020
        self.assertEqual(tick(c, 1020, 1275, error_pct=0.8, **self.BLOCKED).point, TESTED)
        c = self.at_lower_voltage(TrialRole.CHAMPION)
        self.assertEqual(tick(c, 1020, 1275, error_pct=0.8, peak_power_w=None, **self.BLOCKED).point, TESTED)


class RegainTests(unittest.TestCase):
    HIGHER = OperatingPoint(1020, 1285)

    def run_windows(self, c, *errors, **changes):
        for error in errors:
            d = tick(c, 1020, 1280, error_pct=error, **changes)
            if d.changed:
                break
        return d

    def test_errors_that_block_the_next_clock_take_back_voltage(self):
        # On December 27 a warm room left the Gamma 601 at 1110 MHz / 1315 mV with 0.45% errors.
        for phase in (TunePhase.HOLD, TunePhase.MAX_CONFIRM, TunePhase.EFFICIENCY_CONFIRM):
            with self.subTest(phase):
                c = settled(phase)
                c.recheck_misses = 20  # The next clock check is 24 windows away.
                d = self.run_windows(c, 0.4, 0.4, 0.4)
                self.assertEqual((d.point, c.champion, c.role, c.phase),
                                 (self.HIGHER, self.HIGHER, TrialRole.CHAMPION, TunePhase.MAXIMIZE))
                self.assertEqual(c.audit[-1][:2], ("voltage_regained", self.HIGHER))

    def test_three_windows_and_their_average_decide(self):
        c = settled()
        self.assertFalse(self.run_windows(c, 0.4, 0.4).changed)
        c = settled()
        self.run_windows(c, 0.3, 0.2, REGAIN_ERROR_SHARE)
        self.assertEqual(c.champion, TESTED)

    def test_load_ceiling_rejects_and_open_work_keep_the_voltage(self):
        def ceiling(c): c.max_voltage = 1280
        def evidence(c): c.pending_wins = 1
        def climb(c): c.voltage_bridge_origin = OperatingPoint(1020, 1275)
        for name, setup, changes in (("current", None, dict(output_current_max_a=24.7)),
                                     ("power", None, dict(power_w=39.0, peak_power_w=39.3)),
                                     ("reject", None, dict(rejected_delta=1)), ("ceiling", ceiling, {}),
                                     ("evidence", evidence, {}), ("climb", climb, {})):
            with self.subTest(name):
                c = settled()
                c.policy.voltage_probe_max_power_fraction = 1.0
                tick(c, 1020, 1280, error_pct=0.4)
                tick(c, 1020, 1280, error_pct=0.4)
                if setup:
                    setup(c)
                c.audit.clear()
                tick(c, 1020, 1280, error_pct=0.4, **changes)
                self.assertNotIn("voltage_regained", [x[0] for x in c.audit])

    def test_the_trade_and_the_return_do_not_chase_each_other(self):
        c = settled()
        self.assertEqual(tick(c, 1020, 1280, error_pct=0.05, **LOADED).point, UNDERVOLT)
        # The room is as warm as before. Errors grew, but the load leaves no room to go back.
        for _ in range(4):
            tick(c, 1020, 1275, error_pct=0.3, power_w=39.3, peak_power_w=39.4)
        self.assertEqual(c.champion, UNDERVOLT)

    def test_a_clock_given_up_earlier_is_still_remembered(self):
        c = eased()
        for _ in range(3):
            d = tick(c, 1015, 1280, error_pct=0.4)
            if d.changed:
                break
        self.assertIn(c.champion, (OperatingPoint(1015, 1285), OperatingPoint(1020, 1280)))
        self.assertEqual(c.eased_from, TESTED)


class ReturnTests(unittest.TestCase):
    def test_two_windows_with_room_return_without_a_new_comparison(self):
        c = eased()
        self.assertFalse(tick(c, 1015, 1280).changed)
        d = tick(c, 1015, 1280)
        self.assertEqual((d.point, c.champion), (TESTED, TESTED))
        self.assertEqual(c.audit[-1][0], "load_restored")
        tick(c, 1020, 1280)
        self.assertIsNone(c.eased_from)

    def test_room_needs_the_full_planning_margin(self):
        # 39.4 W projects to just over 40 W at the tested clock. No ping-pong.
        c = eased()
        for _ in range(6):
            d = tick(c, 1015, 1280, power_w=39.3, peak_power_w=39.4)
            self.assertNotEqual(d.point, TESTED)
        self.assertEqual(c.eased_from, TESTED)

    def test_one_warm_window_restarts_the_count(self):
        c = eased()
        tick(c, 1015, 1280)
        tick(c, 1015, 1280, power_w=39.3, peak_power_w=39.4)
        c.role, c.champion, c.phase = TrialRole.CHAMPION, LOWER, TunePhase.HOLD
        c.challenger = c.challenger_kind = None
        self.assertFalse(tick(c, 1015, 1280).changed)
        self.assertEqual(c.eased_windows, 1)

    def test_voltage_returns_before_the_clock(self):
        c = eased()
        c.champion = OperatingPoint(1015, 1275)
        tick(c, 1015, 1275)
        self.assertEqual(tick(c, 1015, 1275).point, LOWER)
        tick(c, 1015, 1280)
        self.assertEqual(tick(c, 1015, 1280).point, TESTED)

    def test_two_steps_down_return_one_at_a_time(self):
        c = eased()
        tick(c, 1015, 1280, **NEAR)
        for clock in (1015, 1020):
            tick(c, clock - 5, 1280)
            self.assertEqual(tick(c, clock - 5, 1280).point, OperatingPoint(clock, 1280))

    def test_errors_rejects_and_the_clock_cap_block_the_return(self):
        for changes, cap in ((dict(error_pct=1.2), 1100), (dict(rejected_delta=1), 1100), ({}, 1015)):
            with self.subTest(cap=cap, **changes):
                c = eased()
                for _ in range(3):
                    if c.champion != LOWER or c.role != TrialRole.CHAMPION:
                        break
                    self.assertNotEqual(tick(c, 1015, 1280, cap=cap, **changes).point, TESTED)

    def test_a_better_point_or_a_protective_reset_forgets_the_old_one(self):
        c = eased()
        c.champion = OperatingPoint(1025, 1280)
        tick(c, 1025, 1280)
        self.assertIsNone(c.eased_from)
        for reset in (lambda c: c.interrupt_search("regulator warning"),
                      lambda c: c.reset(OperatingPoint(995, 1280), "protective rollback")):
            c = eased()
            reset(c)
            self.assertIsNone(c.eased_from)
        c = eased()
        c.interrupt_search("telemetry gap", queue_retest=True)
        self.assertEqual(c.eased_from, TESTED)


if __name__ == "__main__":
    unittest.main()
