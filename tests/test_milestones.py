"""Hardware-independent milestone evidence and timing tests."""
import unittest

from tests import test_hardened_profiles as records


class MilestoneTests(unittest.TestCase):
    def setUp(self):
        self.fixture = records.HardenedProfileRegistryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.registry = self.fixture.registry
        self.point = self.fixture.point
        self.now = 1000

    def add(self, count, tail=2050, point=None):
        point = point or self.point
        for _ in range(count):
            self.now += 60
            obs = records.observation(hashrate=tail + 70, p10=tail, frequency=point["frequency_mhz"],
                                      voltage=point["voltage_mv"])
            result = self.fixture.record(now=self.now, obs=obs, point=point)
            self.assertTrue(result["eligible"])
        self.registry.mark_optimizer_qualified(point, "maximum", now=self.now)

    def targets(self):
        status = self.registry.status(now=self.now, include_profiles=False)
        self.assertEqual(status["profiles"], [])
        return {row["target_ghs"]: row for row in status["milestones"]}

    def test_continuous_tier_and_floor_are_both_required(self):
        self.add(29)
        self.assertEqual(self.targets()[2000]["state"], "qualifying")
        self.add(1)
        goals = self.targets()
        self.assertEqual(set(goals), {2000, 2100, 2200, 2300})
        self.assertEqual(goals[2000]["tier"], "bronze")
        self.assertEqual(goals[2000]["state"], "certified")
        self.assertEqual(goals[2000]["floor_ghs"], 2050)
        self.assertEqual(goals[2100]["state"], "awaiting_evidence")
        self.assertFalse(self.registry.verification_active(self.point))
        self.assertEqual(goals[2000]["verified_restarts"], 0)
        self.assertIsNone(self.registry.restore_request())

    def test_separate_exact_pairs_and_next_goal(self):
        self.add(30)
        high = dict(frequency_mhz=1150, voltage_mv=1300)
        self.add(30, 2345, high)
        goals = self.targets()
        self.assertEqual(goals[2000]["point"], self.point)
        self.assertEqual(goals[2200]["point"], high)
        self.assertEqual(goals[2300]["tier"], "bronze")
        self.assertIn(2400, goals)
        self.registry.record_failure(high, "test", now=self.now)
        self.assertEqual(self.targets()[2200]["state"], "awaiting_evidence")
        self.assertEqual(self.targets()[2000]["tier"], "bronze")

    def test_never_round_up_or_borrow_an_old_context(self):
        self.add(30, 2099.9998)
        self.assertEqual(self.targets()[2100]["state"], "awaiting_evidence")
        self.registry.rebind_supply(2)
        self.assertEqual(self.targets()[2000]["state"], "awaiting_evidence")

    def test_pending_failed_expired_and_missing_durable_evidence(self):
        self.add(30)
        profile = self.registry._profile(self.point)
        profile["restart_tests"]["pending"] = {"test_id": "pending"}
        self.assertNotIn("tier", self.targets()[2000])
        self.registry.fail_restart_test(self.point, "offline", now=self.now)
        self.assertNotIn("tier", self.targets()[2000])
        self.add(1)
        self.assertEqual(self.targets()[2000]["state"], "qualifying")
        self.now += self.registry.policy.max_profile_age_seconds + 1
        self.assertNotIn("tier", self.targets()[2000])
        self.registry.last_error = "disk unavailable"
        self.assertEqual(self.targets()[2000]["state"], "unavailable")
