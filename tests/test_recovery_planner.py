"""Offline replay. All settings and durations below are synthetic."""

import copy
import math
import unittest
from dataclasses import replace

from capabilities import OutputCurrentAssessment, OutputCurrentPolicy
from hardened_profiles import HardenedProfileRegistry, HardeningPolicy
from hypertune import OperatingPoint
from recovery import CrashSignal, RecoveryPolicy, RecoveryTracker
from recovery_planner import Context, Episode, Goal, Replay, Step, plan_recovery
from tests.test_hardened_profiles import DEVICE_CONTEXT, observation


START = OperatingPoint(950, 1240)
CLOCK = OperatingPoint(975, 1240)
VOLTAGE = OperatingPoint(950, 1250)
MIDDLE = OperatingPoint(975, 1250)
NEAR = OperatingPoint(1000, 1250)
PEAK = OperatingPoint(1025, 1250)


def qualify(registry, point, floor, *, restart=True, watts=35, limit=44):
    """Drive the real accreditation logic with short fixture-only intervals."""
    def record(now, outdoor):
        registry.observe(
            point, observation(frequency=point.frequency_mhz, voltage=point.voltage_mv,
                               hashrate=floor + 50, p10=floor, outdoor=outdoor, power=watts),
            window_seconds=60, session_id="demo", window_id=f"{point.frequency_mhz}-{now}",
            environment_bucket="demo", max_asic_temp_c=65, max_vr_temp_c=89,
            max_power_w=limit, max_error_pct=1, min_input_voltage_mv=5000, now=now,
        )

    record(1000, 27)
    record(1060, 33)
    registry.mark_optimizer_qualified(
        point, "maximum", summary={"robust_hashrate_ghs": floor + 50},
        environment_bucket="demo", session_id="demo", criteria_version="test", now=1061,
    )
    if restart:
        registry.begin_restart_test(point, source="test", now=1070)
        registry.note_planned_reconnect(point, point, session_id="demo", now=1080)
        record(1140, 30)
        registry.begin_restart_test(point, source="test", now=1150)
        registry.note_planned_reconnect(point, point, session_id="demo", now=1160)
        record(1220, 30)
        # The measured shortcut requires full Platinum even with a short test policy.
        registry._profile(point)["evidence"].update(
            since_failure_longest_streak_seconds=86400, since_failure_windows=120,
            since_failure_days=["2026-01-01", "2026-01-02"])


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.registry = HardenedProfileRegistry(
            "", "fixture", DEVICE_CONTEXT, "test-cooling",
            HardeningPolicy(min_eligible_windows=2, min_recent_eligible_windows=1,
                            soak_seconds=120, required_distinct_days=1, required_restart_tests=1,
                            post_restart_soak_seconds=60, max_profile_age_seconds=86400),
        )
        qualify(self.registry, NEAR, 1950)
        qualify(self.registry, PEAK, 2050)
        self.tracker = RecoveryTracker(RecoveryPolicy(), 1200, 525, 1150, now=5000,
                                       output_current_policy=self.registry.output_current_policy)
        self.tracker.current_assessment = OutputCurrentAssessment(True, 22, False, False)
        self.context = Context("fixture", self.registry.context_id, "supply1", "mild", "power_loss")
        self.state = Replay(
            self.context, "current", now=5000, outdoor_c=30, previous_sustained_ghs=2050,
            visited=(START,), max_voltage_mv=1340, step_mhz=25, step_mv=10,
            trial_limit_w=43.56, peak_w=35, power_slope_w_per_min=0, ready=True,
        )
        self.runs = self.pair((CLOCK, MIDDLE, NEAR, PEAK))

    def pair(self, points, *, prefix="r", seconds=200, rate=1900):
        steps = tuple(Step(point, seconds, seconds * rate, peak_w=36) for point in points)
        return [Episode(self.context, f"{prefix}{i}", 2800 + i * 1000, START, steps, True)
                for i in range(2)]

    def plan(self, goal=Goal.RESTORE, *, runs=None, state=None, permits=lambda a, b: True, **kw):
        return plan_recovery(goal, state or self.state, self.runs if runs is None else runs,
                             registry=self.registry, tracker=self.tracker, permits=permits, **kw)

    def test_two_goals_use_the_same_eligibility_and_preserve_verification(self):
        full = self.plan()
        near = self.plan(Goal.RESUME_TUNING)
        self.assertEqual(full.route, (START, CLOCK, MIDDLE, NEAR, PEAK))
        self.assertEqual(near.route, full.route[:-1])
        self.assertEqual((full.floor_ghs, near.floor_ghs), (2050, 1950))
        self.assertEqual((full.ramp_seconds, near.ramp_seconds), (800, 600))
        self.assertEqual((full.lost_gh, near.lost_gh), (120000, 90000))
        self.assertEqual(full.soak_seconds, near.soak_seconds)
        self.assertEqual(near.soak_seconds, 1800)
        self.assertEqual(self.plan(Goal.RESUME_TUNING, resume_fraction=0.96), full)

    def test_fastest_route_and_work_lost_tiebreak(self):
        for seconds, rate in ((190, 1800), (200, 1910)):
            other = self.pair((VOLTAGE, MIDDLE, NEAR, PEAK), prefix="s", seconds=seconds, rate=rate)
            self.assertEqual(self.plan(runs=self.runs + other).route[1], VOLTAGE)
        # Neither fragments from two boots nor duplicate exports establish a route.
        short = self.pair((CLOCK, MIDDLE))
        rest = [replace(r, start=MIDDLE) for r in self.pair((NEAR, PEAK), prefix="z")]
        for runs in (short + rest, self.runs[:1] * 3, self.runs + short[:1]):
            self.assertEqual(self.plan(runs=runs).action, "ordinary_recovery")

    def test_exact_prefix_required_on_replan(self):
        state = replace(self.state, visited=(START, CLOCK))
        result = self.plan(state=state)
        self.assertEqual((result.route[0], result.ramp_seconds), (CLOCK, 600))
        wrong = replace(state, visited=(START, VOLTAGE, MIDDLE))
        self.assertEqual(self.plan(state=wrong).action, "ordinary_recovery")
        reached = replace(state, visited=(START, CLOCK, MIDDLE, NEAR))
        self.assertEqual(self.plan(Goal.RESUME_TUNING, state=reached).action, "verify")
        self.assertEqual(self.plan(state=reached).route, (NEAR, PEAK))

    def test_reconnect_is_separate_from_a_real_boot(self):
        state = replace(self.state, context=replace(self.context, event="reconnect"))
        self.assertEqual(self.plan(state=state).action, "ordinary_recovery")
        result = self.plan(state=replace(state, checkpoint_verified=True))
        self.assertEqual((result.action, result.route), ("reattach", ()))
        self.assertEqual(self.plan(state=replace(self.state, checkpoint_verified=True)).action, "compare")
        for event in ("unclassified", "unexpected_reset", "crash", "planned_reboot"):
            changed = replace(self.context, event=event)
            self.assertFalse(self.plan(state=replace(self.state, context=changed)).route)

    def test_crash_never_recovers_to_the_failed_point(self):
        ctx = replace(self.context, event="crash")
        state = replace(self.state, context=ctx, failed_point=PEAK)
        runs = [replace(r, context=ctx) for r in self.runs]
        self.assertEqual(self.plan(state=state, runs=runs).route[-1], NEAR)
        for point in (None, MIDDLE, CLOCK, START):
            self.assertFalse(self.plan(state=replace(state, failed_point=point), runs=runs).route)

    def test_unverified_or_incompatible_evidence_is_not_reused(self):
        for key in ("device_id", "context_id", "setup", "environment_band", "event"):
            ctx = replace(self.context, **{key: "different"})
            self.assertFalse(self.plan(runs=[replace(r, context=ctx) for r in self.runs]).route)
        for key in ("device_id", "context_id"):
            ctx = replace(self.context, **{key: "different"})
            self.assertEqual(self.plan(state=replace(self.state, context=ctx)).action, "hold")
        failed = replace(self.runs[0], boot_id="failed", ended_at=3500, verified=False)
        self.assertFalse(self.plan(runs=[failed] + self.runs).route)
        self.assertFalse(self.plan(runs=self.runs + [failed]).route)
        self.assertTrue(self.plan(runs=[replace(failed, ended_at=1500)] + self.runs).route)

    def test_no_fast_path_through_unverified_steps_or_missing_data(self):
        for field, value in (("seconds", 0), ("seconds", math.nan), ("useful_gh", -1),
                             ("useful_gh", math.inf)):
            runs = [replace(r, steps=(replace(r.steps[0], **{field: value}),) + r.steps[1:])
                    for r in self.runs]
            self.assertFalse(self.plan(runs=runs).route)
        for end in (math.nan, 5001, -90000):
            self.assertFalse(self.plan(runs=[replace(r, ended_at=end) for r in self.runs]).route)
        for previous in (0, None, math.inf, math.nan):
            self.assertFalse(self.plan(state=replace(self.state, previous_sustained_ghs=previous)).route)

    def test_caps_floors_and_fresh_checks_are_mandatory(self):
        for points in ((NEAR,), (MIDDLE, NEAR), (CLOCK, START, VOLTAGE, MIDDLE, NEAR)):
            self.assertFalse(self.plan(runs=self.pair(points)).route)
        for changes in (dict(step_mhz=5), dict(step_mv=5), dict(max_voltage_mv=1245),
                        dict(outdoor_c=33), dict(outdoor_c=None), dict(now=100000)):
            self.assertFalse(self.plan(state=replace(self.state, **changes)).route)
        # An intervening floor at 965 MHz screens out the 950 -> 975 MHz shortcut.
        guard = lambda a, b: not (a.frequency_mhz < 965 <= b.frequency_mhz and b.voltage_mv < 1250)
        self.assertFalse(self.plan(permits=guard).route)
        other = self.pair((VOLTAGE, MIDDLE, NEAR), prefix="s")
        self.assertEqual(self.plan(permits=guard, runs=self.runs + other).route[1], VOLTAGE)
        self.tracker.runtime_max_frequency = 1000
        self.assertEqual(self.plan().route[-1], NEAR)
        self.tracker.runtime_max_frequency = 975
        self.assertFalse(self.plan().route)

    def test_unreleased_recovery_or_electrical_containment_blocks_shortcuts(self):
        self.assertEqual(self.plan(state=replace(self.state, ready=False)).action, "hold")
        self.tracker.hold = True
        self.assertEqual(self.plan().action, "hold")
        self.tracker.hold = False
        self.tracker.cooldown_until = 5001
        self.assertEqual(self.plan().action, "hold")
        self.tracker.record_crash(CrashSignal("regulator_off", "test"), 1100, 1300, {}, now=4900)
        self.tracker.cooldown_until = 0
        self.assertFalse(self.plan().route)

    def test_preview_never_creates_or_modifies_persistent_requests(self):
        self.registry.request_recovery_restore(PEAK, "unexpected_reset", now=4900)
        before = copy.deepcopy(self.registry.data)
        self.assertEqual(self.plan().route[-1], NEAR)
        self.assertEqual(self.registry.data, before)
        self.registry.last_error = "fixture persistence failure"
        self.assertFalse(self.plan().route)

    def test_pending_failed_point_cannot_be_an_intermediate_step(self):
        self.registry.request_recovery_restore(CLOCK, "unexpected_reset", now=4900)
        self.assertFalse(self.plan().route)

    def test_do_not_interrupt_a_restore_already_in_progress(self):
        self.registry.request_recovery_restore(PEAK, "unexpected_reset", now=4900)
        self.registry.choose_restore_target(outdoor_temperature_c=30, runtime_max_frequency_mhz=1200,
                                            max_voltage_mv=1340, now=4990)
        self.assertEqual(self.plan().action, "hold")

    def test_current_boot_and_expired_evidence_do_not_count(self):
        self.assertFalse(self.plan(state=replace(self.state, boot_id="r1")).route)
        failed = replace(self.runs[0], boot_id="bad", verified=False, ended_at=math.nan)
        self.assertFalse(self.plan(runs=self.runs + [failed]).route)
        self.assertFalse(self.plan(state=replace(self.state, now=90000)).route)

    def test_first_step_needs_power_forecast_and_configured_current_evidence(self):
        for changes in (dict(peak_w=42.5), dict(peak_w=math.nan), dict(power_slope_w_per_min=9),
                        dict(power_slope_w_per_min=math.nan), dict(peak_w=25, trial_limit_w=28)):
            self.assertFalse(self.plan(state=replace(self.state, **changes)).route)
        self.tracker.output_current_policy = None
        self.assertEqual(self.plan().action, "hold")
        self.tracker.output_current_policy = OutputCurrentPolicy()
        self.tracker.current_assessment = None
        self.assertFalse(self.plan().route)
        self.tracker.current_assessment = OutputCurrentAssessment(True, 26, True, False)
        self.assertFalse(self.plan().route)
        self.tracker.current_assessment = OutputCurrentAssessment(True, 22, False, False)
        self.assertTrue(self.plan().route)

    def test_602_has_its_own_steps_power_and_identity(self):
        self.registry = HardenedProfileRegistry(
            "", "fixture-b", dict(DEVICE_CONTEXT, board_version="602", fingerprint="fixture-b"),
            "other-cooling", self.registry.policy,
        )
        self.assertIsNone(self.registry.output_current_policy)
        self.tracker = RecoveryTracker(RecoveryPolicy(), 900, 525, 1150, now=5000)
        ctx = Context("fixture-b", self.registry.context_id, "supply2", "mild", "planned_reboot")
        start = OperatingPoint(525, 1150)
        end = OperatingPoint(535, 1150)
        qualify(self.registry, end, 1050, watts=25, limit=28)
        state = replace(self.state, context=ctx, visited=(start,), step_mhz=5, step_mv=5,
                        trial_limit_w=28, peak_w=25, max_voltage_mv=1200, previous_sustained_ghs=1800)
        steps = (Step(OperatingPoint(530, 1150), 200, 210000, 25), Step(end, 200, 212000, 26))
        runs = [replace(r, context=ctx, start=start, steps=steps) for r in self.runs]
        self.assertEqual(self.plan(state=state, runs=runs).route[-1], end)
        self.assertFalse(self.plan(Goal.RESUME_TUNING, state=state, runs=runs).route)
        self.assertFalse(self.plan(state=state, runs=[replace(r, steps=steps[1:]) for r in runs]).route)
        self.assertFalse(self.plan(state=replace(state, peak_w=27.5), runs=runs).route)
        self.assertFalse(self.plan(state=state).route)

    def test_restart_qualification_is_required_even_for_tuning(self):
        self.registry = HardenedProfileRegistry(
            "", "fixture", DEVICE_CONTEXT, "test-cooling", self.registry.policy,
        )
        qualify(self.registry, NEAR, 1950, restart=False)
        for goal in Goal:
            result = self.plan(goal)
            self.assertEqual(result.action, "ordinary_recovery")
            self.assertIn("no eligible destination", result.reason)

    def test_invalid_mode_and_ratio_are_rejected(self):
        with self.assertRaises(ValueError):
            self.plan("restore")
        for value in (0, True, math.nan, 1.01):
            with self.assertRaises(ValueError):
                self.plan(Goal.RESUME_TUNING, resume_fraction=value)
