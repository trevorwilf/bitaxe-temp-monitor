"""Exercise the real route journal, selector and independent restore eligibility offline."""
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hypertune import OperatingPoint
from performance import OperatingHistory
from recovery_routes import RecoveryRoutes, previous_hour, interval_allowed
from safety_governor import CurrentForecast
from tests import test_recovery_planner as fixtures
from tests.test_recovery_planner import START, CLOCK, MIDDLE, NEAR, PEAK
from tests.test_sustained_search import sample
from tests.test_timing_margin import controller


class RoutesTests(unittest.TestCase):
    def setUp(self):
        with ExitStack() as stack:
            d = stack.enter_context(tempfile.TemporaryDirectory())
            self.history = OperatingHistory(str(Path(d) / "history.sqlite3"), {}, 0)
            stack.callback(self.history.close)
            setup = fixtures.PlannerTests()
            setup.setUp()
            self.registry, self.tracker = setup.registry, setup.tracker
            self.timing = controller()
            self.routes = RecoveryRoutes(self.history)
            self.settings = {"hypertune_supply_revision": 1}
            self.addCleanup(stack.pop_all().close)

    def arm(self, epoch):
        self.now, self.boot = epoch, epoch - 300
        self.request = self.registry.request_recovery_restore(OperatingPoint(1100, 1300), "reset", now=epoch)
        self.routes.arm(self.request, "unexpected_reset", epoch)
        self.routes.reference = {"useful_ghs": 2050}
        return self.evaluate(START)

    def info(self):
        return dict(hashRate=2050, sharesAccepted=int(self.now), sharesRejected=0, power=31,
                    uptimeSeconds=self.now-self.boot, miningPaused=False)

    def evaluate(self, point, ready=True, anchor=False):
        o = sample(point.frequency_mhz, point.voltage_mv, peak_power_w=33, power_w=32,
                   min_input_voltage_mv=5200, output_current_max_a=22)
        return self.routes.window(self.now, self.info(), o, self.request, ready=ready,
                 registry=self.registry, tracker=self.tracker, timing=self.timing, settings=self.settings,
                 step_mhz=25, step_mv=10, max_mv=1340, trial_w=43.56, outdoor=30, cap=1200,
            forecast=CurrentForecast(), confirmed_anchor=anchor)

    def advance(self, point, readback=True):
        self.routes.requested(self.now, point, True)
        for i in range(40):
            self.now += 5
            self.routes.poll(self.now, self.info())
            if i == 1 and readback:
                self.routes.verified(point)
        return self.evaluate(point)

    def record(self, epoch):
        self.arm(epoch)
        for point in (CLOCK, MIDDLE, NEAR, PEAK):
            self.advance(point)
        self.request["status"] = "completed"
        self.request["target"] = {"point": PEAK.as_dict()}
        self.evaluate(PEAK)
        self.assertEqual(self.routes.status["action"], "verified")

    def test_two_distinct_boot_routes_then_replan_with_approved_target(self):
        self.record(2000)
        self.record(3100)
        plan = self.arm(4500)
        self.assertIsNotNone(plan, self.routes.status)
        self.assertEqual(plan.route, (START, CLOCK, MIDDLE, NEAR))
        self.assertEqual(plan.ramp_seconds, 600)
        self.assertEqual(plan.boots, 2)
        target = self.registry.choose_restore_target(
            outdoor_temperature_c=30, runtime_max_frequency_mhz=1200, max_voltage_mv=1340,
            now=4500, preferred_point=plan.route[-1].as_dict())
        self.assertEqual(target["point"], NEAR.as_dict())
        self.request = self.registry.restore_request()
        remaining = self.advance(CLOCK)
        self.assertEqual(remaining.route, (CLOCK, MIDDLE, NEAR))
        self.assertEqual(remaining.ramp_seconds, 400)
        self.assertFalse(self.evaluate(CLOCK, ready=False))
        self.assertIsNone(self.routes.target)

    def test_restore_goal_prefers_the_strongest_qualified_floor(self):
        self.settings["hypertune_recovery_resume_tuning"] = False
        self.record(2000)
        self.record(3100)
        self.assertEqual(self.arm(4500).route[-1], PEAK)

    def test_supply_change_or_failure_invalidates_a_previously_valid_route(self):
        self.record(2000)
        self.record(3100)
        self.settings["hypertune_supply_revision"] += 1
        self.assertFalse(self.arm(4500).route)
        self.settings["hypertune_supply_revision"] -= 1
        self.assertTrue(self.arm(4900).route)
        self.assertFalse(self.advance(CLOCK, readback=False))
        self.assertFalse(self.arm(5600).route)

    def test_poll_gaps_resets_rollback_and_rejects_cannot_be_learned(self):
        for i, bad in enumerate(("gap", "reject", "counter", "boot", "rollback", "offline")):
            with self.subTest(bad=bad):
                self.arm(2000 + i * 300)
                self.routes.requested(self.now, CLOCK if bad != "rollback" else OperatingPoint(900, 1240), True)
                self.now += 15 if bad == "gap" else 5
                info = self.info()
                if bad == "reject":
                    info["sharesRejected"] = 1
                if bad == "counter":
                    info["sharesAccepted"] = 1
                if bad == "boot":
                    info["uptimeSeconds"] = 1
                self.routes.poll(self.now, None if bad == "offline" else info)
                self.assertFalse(self.routes.request_id)
                self.assertEqual(self.routes.status["action"], "ordinary_recovery")

    def test_interior_voltage_floor_and_failed_points_are_checked(self):
        middle = OperatingPoint(960, START.voltage_mv)
        self.assertFalse(interval_allowed(START, CLOCK, self.timing, self.tracker, middle, 5000))
        with patch.object(self.timing, "resume_allowed", side_effect=lambda p, now: p != middle):
            self.assertFalse(interval_allowed(START, CLOCK, self.timing, self.tracker, None, 5000))

    def test_reference_requires_a_recent_complete_hour(self):
        for self.now in range(0, 3610, 5):
            self.boot = -300
            self.history.record(self.now, self.info(), 21)
        self.assertEqual(previous_hour(self.history.db, 3610)["useful_ghs"], 2050)
        self.assertIsNone(previous_hour(self.history.db, 6000))

    def test_completion_alone_cannot_certify_another_setting(self):
        self.arm(2000)
        self.advance(CLOCK)
        self.request.update(status="completed", target={"point": NEAR.as_dict()})
        self.evaluate(CLOCK)
        self.assertEqual(self.routes.status["action"], "ordinary_recovery")
        self.assertEqual(self.history.db.execute("SELECT verified FROM recovery_routes").fetchone()[0], 0)

    def test_ordinary_ramp_is_recorded_without_claiming_a_restore(self):
        self.arm(2000)
        self.advance(CLOCK)
        with patch.object(self.registry, "preview_restore_profiles", return_value=[]):
            self.evaluate(CLOCK, anchor=True)
        self.assertEqual(self.routes.status["action"], "ordinary_recovery")
        self.assertEqual(self.registry.restore_request()["status"], "waiting_for_candidate")
        self.assertEqual(self.history.db.execute("SELECT verified FROM recovery_routes").fetchone()[0], 1)
