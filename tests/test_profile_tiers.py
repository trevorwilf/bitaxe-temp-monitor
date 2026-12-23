"""Offline evidence, selection and one-boot recovery tests."""
import copy
import unittest
from dataclasses import replace

from hardened_profiles import HardeningPolicy
from profile_tiers import CleanClimb, tier_status
from tests import test_hardened_profiles as records
from tests import test_recovery_planner as planner


class TierTests(unittest.TestCase):
    def setUp(self):
        self.fixture = records.HardenedProfileRegistryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.soak_qualify()
        self.registry = self.fixture.registry
        self.point = self.fixture.point
        self.profile = self.registry._profile(self.point)
        self.policy = HardeningPolicy()
        self.registry.update_policy(self.policy)

    def evidence(self, seconds, tests):
        self.profile["evidence"].update(since_failure_longest_streak_seconds=seconds,
            since_failure_days=["2026-12-01", "2026-12-02"], since_failure_windows=120,
            consecutive_eligible_windows=3)
        self.profile["restart_tests"]["history"] = [
            dict(test_id=str(i), outcome="passed", point=dict(self.point), completed_at_epoch=1040+i)
            for i in range(tests)]
        self.registry._refresh_level(self.profile, 1100)

    def name(self, now=1100):
        return tier_status(self.profile, self.policy, now)["name"]

    def target(self, purpose="clean", current=None, **kw):
        args = dict(outdoor=30, cap=1150, max_mv=1300, now=1100)
        return self.registry.tier_target(current or planner.START, purpose=purpose, **{**args, **kw})

    def test_thresholds_are_continuous_and_never_add_disjoint_runs(self):
        for seconds, tests, name in [
            (1799, 3, "unrated"), (1800, 0, "bronze"), (7199, 1, "bronze"),
            (7200, 0, "bronze"), (7200, 1, "silver"), (28799, 2, "silver"),
            (28800, 2, "gold"), (86399, 2, "gold"), (86400, 2, "platinum")]:
            with self.subTest(seconds=seconds, tests=tests):
                self.evidence(seconds, tests)
                self.assertEqual(self.name(), name)
        self.profile["evidence"]["since_failure_windows"] = 119
        self.assertEqual(self.name(), "gold")
        self.profile["evidence"].update(since_failure_windows=120, since_failure_days=["one", "one"])
        self.assertEqual(self.name(), "gold")

    def test_failed_duplicate_foreign_future_and_expired_evidence(self):
        self.evidence(86400, 2)
        history = self.profile["restart_tests"]["history"]
        history[1]["test_id"] = history[0]["test_id"]
        self.assertEqual(self.name(), "silver")
        history[0]["point"] = planner.PEAK.as_dict()
        history[1]["completed_at_epoch"] = 1201
        self.assertEqual(self.name(), "bronze")
        history.append(dict(outcome="failed", completed_at_epoch=1070))
        self.assertEqual(self.name(), "unrated")
        self.evidence(86400, 2)
        self.assertEqual(self.name(1061 + self.policy.max_profile_age_seconds), "unrated")
        self.profile["failures"]["last_at_epoch"] = 1050
        self.assertEqual(self.name(), "unrated")
        self.profile["accreditation"]["optimizer_current"] = False
        self.assertEqual(self.name(), "unrated")

    def test_bronze_only_parks_down_within_bounds_and_same_supply(self):
        self.evidence(1800, 0)
        self.assertIsNone(self.target())
        self.assertIsNone(self.target("park"))
        self.assertIsNone(self.target("park", planner.PEAK, minimum=(1010, 1200)))
        self.assertEqual(self.target("park", planner.PEAK)["point"], self.point)
        self.assertEqual(self.target("park", planner.NEAR)["tier"]["name"], "bronze")
        previous = self.registry.context_id
        self.registry.rebind_supply(2)
        self.assertIsNone(self.target("park", planner.PEAK))
        self.registry.rebind_supply(1)
        self.assertEqual(previous, self.registry.context_id)
        self.assertIsNotNone(self.target("park", planner.PEAK))

    def test_silver_clean_only_and_no_shared_accreditation(self):
        self.evidence(7200, 1)
        before = copy.deepcopy(self.profile["restart_tests"])
        self.assertEqual(self.target()["tier"]["name"], "silver")
        self.assertFalse(self.target()["recovery_eligible"])
        for kw in (dict(outdoor=None), dict(outdoor=32), dict(max_mv=1249), dict(cap=999)):
            self.assertIsNone(self.target(**kw))
        self.assertEqual(self.profile["restart_tests"], before)
        self.profile["restart_tests"]["pending"] = {"stage": "post_restart_soak"}
        self.assertIsNone(self.target())
        self.profile["restart_tests"]["pending"] = None
        self.registry.request_recovery_restore(planner.PEAK, "reset", now=1090)
        self.assertIsNone(self.target())
        self.assertIsNone(self.target("park", planner.PEAK))

    def test_gold_preferred_over_faster_silver_and_reported_on_dashboard(self):
        self.evidence(28800, 2)
        planner.qualify(self.registry, planner.PEAK, 2200, restart=False)
        other = self.registry._profile(planner.PEAK)
        other["evidence"].update(since_failure_longest_streak_seconds=7200, consecutive_eligible_windows=3)
        other["restart_tests"]["history"] = [dict(test_id="B", point=planner.PEAK.as_dict(),
            outcome="passed", completed_at_epoch=1070)]
        self.assertEqual(self.target()["point"], self.point)
        self.assertEqual(self.target(exact=planner.PEAK.as_dict())["tier"]["name"], "silver")
        status = self.registry.status(current_point=self.point, include_profiles=False, now=1100)
        self.assertEqual(status["tier_counts"], dict(gold=1, silver=1, bronze=0, platinum=0))
        self.assertFalse(status["profiles"])
        self.assertEqual(status["current_profile"]["tier"]["name"], "gold")

    def arm(self):
        self.registry.update_policy(replace(self.policy, post_restart_soak_seconds=60, recovery_soak_seconds=120))
        self.evidence(7200, 1)
        pending = self.registry.note_planned_reconnect(planner.START, planner.START, now=1070)
        self.climb = CleanClimb()
        self.climb.arm(pending, self.registry.context_id)
        self.assertTrue(self.climb.test_id)
        return self.climb

    def step(self, point, now, ready=True, persisted=True):
        obs = records.observation(frequency=point.frequency_mhz, voltage=point.voltage_mv)
        obs.point = point
        result = self.fixture.record(now=now, point=point.as_dict(), obs=obs)
        if not persisted:
            result["persisted"] = False
        return self.climb.observe(obs, result, registry=self.registry, ready=ready,
                                  outdoor=30, cap=1100, max_mv=1300, now=now)

    def test_clean_restart_uses_verified_event_and_separate_destination_soak(self):
        climb = self.arm()
        self.assertEqual(self.step(planner.START, 1130)["point"], self.point)
        self.assertEqual(climb.status["action"], "climbing")
        self.step(planner.MIDDLE, 1190)
        self.step(planner.NEAR, 1250)
        self.assertEqual(climb.status["action"], "verifying")
        self.step(planner.NEAR, 1310)
        self.assertEqual(climb.status["action"], "completed")
        self.assertFalse(climb.test_id)
        self.assertFalse(self.profile["recovery_tests"]["history"])
        self.assertIsNone(self.registry.restore_request())

    def test_clean_restart_loses_intent_on_gap_write_failure_or_new_context(self):
        for cause in ("gap", "write", "supply"):
            with self.subTest(cause=cause):
                climb = self.arm()
                if cause == "supply":
                    self.registry.rebind_supply(3)
                self.assertIsNone(self.step(planner.START, 1130, cause != "gap", cause != "write"))
                self.assertEqual(climb.status["action"], "cancelled")
                self.assertIsNone(climb.test_id)

    def test_automatic_test_never_arms_clean_restart(self):
        self.registry.begin_restart_test(self.point, source="automatic", now=1070)
        pending = self.registry.note_planned_reconnect(self.point, self.point, now=1080)
        climb = CleanClimb()
        climb.arm(pending, self.registry.context_id)
        self.assertIsNone(climb.test_id)

    def test_even_relaxed_policies_do_not_route_to_gold_after_faults(self):
        fixture = planner.PlannerTests()
        fixture.setUp()
        for point in (planner.NEAR, planner.PEAK):
            fixture.registry._profile(point)["evidence"]["since_failure_longest_streak_seconds"] = 28800
        self.assertEqual(fixture.plan().action, "ordinary_recovery")
