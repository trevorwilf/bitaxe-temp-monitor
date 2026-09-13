"""External cooling must remove fan dependencies without removing other gates."""

from dataclasses import replace
import unittest

import config
from capabilities import assess_capability
from hypertune import OperatingPoint, OptimizerPolicy
from recovery import RecoveryPolicy, RecoveryTracker, evaluate_recovery_health
from timing_margin import TimingMarginPolicy
from tests.test_capabilities import gamma_info
from tests.test_hypertune import controller, observation
from tests.test_recovery import healthy_info
from tests.test_timing_margin import (
    BASE_TIME,
    controller as timing_controller,
    observation as timing_observation,
)


class ExternalCoolingTests(unittest.TestCase):
    def test_setting_is_validated_and_scoped_to_one_miner(self):
        defaults = config.get_default_config()
        self.assertTrue(defaults["fan_telemetry_enabled"])
        miner = config._new_miner("Gamma", "192.168.1.10", "External", "AA:BB:CC:DD:EE:01")
        miner["policy_overrides"] = {"fan_telemetry_enabled": False}
        effective = config.effective_config_for_miner(defaults, miner)
        self.assertFalse(effective["fan_telemetry_enabled"])
        self.assertTrue(defaults["fan_telemetry_enabled"])
        for policy in (OptimizerPolicy, TimingMarginPolicy, RecoveryPolicy):
            self.assertFalse(policy.from_config(effective).fan_telemetry_enabled)
            self.assertTrue(policy.from_config({}).fan_telemetry_enabled)
        for value in ("false", 0, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                config.validate_global_settings({"fan_telemetry_enabled": value})

    def test_capability_requires_only_applicable_telemetry(self):
        info = gamma_info()
        info.pop("fanspeed")
        info.pop("fanrpm")
        defaults = {"defaultFrequency": 525, "defaultVoltage": 1150}
        for mode in ("commission", "active"):
            with self.subTest(mode=mode):
                self.assertFalse(assess_capability(info, defaults, mode).allowed)
                self.assertTrue(assess_capability(
                    info, defaults, mode, fan_telemetry_enabled=False
                ).allowed)
                unsafe = dict(info, temp=None)
                self.assertFalse(assess_capability(
                    unsafe, defaults, mode, fan_telemetry_enabled=False
                ).allowed)

    def test_frontier_and_voltage_probe_work_without_fan_but_keep_limits(self):
        tune = controller()
        tune.policy = replace(tune.policy, fan_telemetry_enabled=False)
        for fan, rpm in ((None, None), (0, 0), (100, 0)):
            with self.subTest(fan=fan, rpm=rpm):
                live = observation(OperatingPoint(1000, 1200), 2000,
                                   fan=fan, fan_rpm=rpm, error=0.1)
                preflight = tune.preflight(live)
                self.assertTrue(preflight["eligible"], preflight)
                self.assertFalse(tune._cooling_pressure(live)["active"])
                allowed, reason = tune._voltage_probe_allowed(live)
                self.assertTrue(allowed, reason)
                for changes in ({"asic_temp_c": 80}, {"vr_temp_c": 100},
                                {"power_w": 55}, {"min_input_voltage_mv": 4000},
                                {"fault_active": True}, {"mining_paused": True},
                                {"asic_temp_slope_c_per_min": 3}):
                    unsafe = replace(live, **changes)
                    self.assertFalse(tune.preflight(unsafe)["eligible"], changes)
                    self.assertFalse(tune._voltage_probe_allowed(unsafe)[0], changes)
        onboard = controller()
        self.assertFalse(onboard.preflight(observation(
            OperatingPoint(1000, 1200), 2000, fan=None, fan_rpm=None
        ))["eligible"])

    def test_timing_margin_can_probe_with_external_fan(self):
        for fan, rpm in ((None, None), (0, 0), (100, 0)):
            with self.subTest(fan=fan, rpm=rpm):
                tuner = timing_controller(TimingMarginPolicy(fan_telemetry_enabled=False))
                decision = tuner.observe(
                    timing_observation(fan=fan, fan_rpm=rpm),
                    active_mode=True, can_adjust=True, now=BASE_TIME,
                )
                self.assertEqual(decision.point, OperatingPoint(895, 1180))
                unsafe_tuner = timing_controller(TimingMarginPolicy(fan_telemetry_enabled=False))
                unsafe = unsafe_tuner.observe(
                    timing_observation(fan=fan, fan_rpm=rpm, temp=70),
                    active_mode=True, can_adjust=True, now=BASE_TIME,
                )
                self.assertNotEqual(unsafe.point, OperatingPoint(895, 1180))

    def test_recovery_ignores_external_fan_but_preserves_fault_checks(self):
        policy = RecoveryPolicy(fan_telemetry_enabled=False)
        for fan, rpm in ((None, None), (0, 0), (100, 0)):
            with self.subTest(fan=fan, rpm=rpm):
                info = healthy_info(fanspeed=fan, fanrpm=rpm)
                healthy, reasons = evaluate_recovery_health(info, 1070, 525, 1150, policy)
                self.assertTrue(healthy, reasons)
                self.assertFalse(evaluate_recovery_health(
                    info, 1070, 525, 1150, RecoveryPolicy()
                )[0])
                tracker = RecoveryTracker(policy, 1000, 525, 1150)
                for now in (100, 135, 170):
                    self.assertIsNone(tracker.inspect(info, 1070, 1150, True, now=now))
                for fault in ({"voltage": 4000}, {"power_fault": "overcurrent"},
                              {"miningPaused": True}, {"hashRate": 0, "hashRate_1m": 0}):
                    self.assertFalse(evaluate_recovery_health(
                        dict(info, **fault), 1070, 525, 1150, policy
                    )[0], fault)


if __name__ == "__main__":
    unittest.main()
