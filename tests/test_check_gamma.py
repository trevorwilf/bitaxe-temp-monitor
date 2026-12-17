import json
from pathlib import Path
import unittest
from unittest.mock import patch

import config
from hypertune import OptimizerPolicy
from recovery import RecoveryPolicy
from scripts.check_gamma import assess, read
from tests.test_capabilities import gamma_info
from timing_margin import TimingMarginPolicy


class GammaCheckTests(unittest.TestCase):
    def setUp(self):
        self.asic = dict(defaultFrequency=525, defaultVoltage=1150)
        self.samples = [
            (i * 5, gamma_info(version="v2.15.4", uptimeSeconds=600 + i * 5, sharesAccepted=100 + i,
                               sharesRejected=0, errorPercentage=0.01, vrTemp=51,
                               hashrateMonitor={"asics": [{"domains": [268, 270, 267, 275]}]},
                               stratumUser="private-worker", wifiPass="private-value"))
            for i in range(37)
        ]

    def test_healthy_uninstrumented_fan_and_sanitized_summary(self):
        for _, info in self.samples:
            info.pop("fanspeed")
            info.pop("fanrpm")
        result = assess(self.samples, self.asic)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["accepted_delta"], 36)
        self.assertEqual(result["peak_output_a"], 12)
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn(self.samples[0][1]["macAddr"], json.dumps(result))

    def test_per_miner_example_matches_the_preflight_floor_and_leaves_global_defaults_alone(self):
        path = Path(__file__).resolve().parents[1] / "scripts" / "gamma-601-policy-overrides.json"
        overrides = json.loads(path.read_text(encoding="utf8"))
        default = config.get_default_config()
        effective = config.effective_config_for_miner(default, {"policy_overrides": overrides})
        self.assertEqual(default["hypertune_bridge_frequency_step_mhz"], 5)
        self.assertEqual(default["hypertune_setting_verify_timeout_seconds"], 30)
        self.assertEqual(effective["hypertune_bridge_frequency_step_mhz"], 25)
        self.assertEqual(effective["hypertune_setting_verify_timeout_seconds"], 15)
        for p in (OptimizerPolicy, RecoveryPolicy, TimingMarginPolicy):
            policy = p.from_config(effective)
            self.assertFalse(policy.fan_telemetry_enabled)
            self.assertEqual(policy.min_input_voltage_mv, 5000)
        for _, info in self.samples:
            info["voltage"] = overrides["recovery_min_input_voltage_mv"]
        self.assertTrue(assess(self.samples, self.asic)["passed"])
        self.samples[-1][1]["voltage"] -= 1
        self.assertFalse(assess(self.samples, self.asic)["passed"])

    def test_single_bad_poll_fails_the_check(self):
        for change in (dict(macAddr="00:00:00:00:00:01"), dict(version="v2.15.3"),
                       dict(hashRate=0), dict(current=25000), dict(vrTemp=89), dict(power=40),
                       dict(voltage=4700), dict(voltage=4999), dict(errorPercentage=1.1), dict(power_fault="fault"),
                       dict(uptimeSeconds=0), dict(sharesAccepted=0), dict(stratumConnected=False),
                       dict(miningPaused=True), dict(actualFrequency=510), dict(coreVoltageActual=999),
                       dict(hashrateMonitor={"asics": [{"domains": [305, 412, 282, 0]}]})):
            with self.subTest(change=change):
                samples = self.samples.copy()
                at, info = samples[9]
                samples[9] = at, dict(info, **change)
                self.assertFalse(assess(samples, self.asic)["passed"])

    def test_live_option_still_requires_one_unchanged_point_and_share_progress(self):
        for _, info in self.samples:
            info.update(frequency=605, actualFrequency=606.25, expectedHashrate=1234, hashRate=1220)
        self.assertFalse(assess(self.samples, self.asic)["passed"])
        self.assertTrue(assess(self.samples, self.asic, stock=False)["passed"])
        self.samples[1][1].update(frequency=610, actualFrequency=610)
        self.assertFalse(assess(self.samples, self.asic, stock=False)["passed"])
        for _, info in self.samples:
            info.update(frequency=605, actualFrequency=606.25, sharesAccepted=0)
        self.assertFalse(assess(self.samples, self.asic, stock=False)["passed"])

    @patch("scripts.check_gamma.requests.get")
    def test_only_two_read_endpoints_without_redirects(self, get):
        get.return_value.status_code = 200
        get.return_value.json.return_value = {}
        for endpoint in ("asic", "info"):
            self.assertEqual(read("192.0.2.1", endpoint), {})
            get.assert_called_with(f"http://192.0.2.1/api/system/{endpoint}", allow_redirects=False, timeout=(2, 4))
        get.return_value.status_code = 302
        with self.assertRaises(ValueError):
            read("192.0.2.1", "info")
        with self.assertRaises(ValueError):
            read("192.0.2.1", "restart")
        self.assertEqual(get.call_count, 3)
