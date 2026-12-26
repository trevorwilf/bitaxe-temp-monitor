"""A slow rise in load costs one 5 MHz step instead of the load guard's 25 MHz cut."""

import unittest

from hypertune import EASE_CURRENT_A, EASE_POWER_W, OperatingPoint, TrialRole, TunePhase
from tests.test_sustained_search import tick, tuner

TESTED = OperatingPoint(1020, 1280)
LOWER = OperatingPoint(1015, 1280)
# The fixture's budget is 40 W and its current warning is 25 A.
NEAR = dict(power_w=39.7, peak_power_w=39.8)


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
                    d = tick(c, 1020, 1280, **load)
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
