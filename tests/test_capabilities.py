import unittest

from capabilities import (
    assess_capability,
    capability_context,
    lookup_capability,
    parse_firmware_version,
    OutputCurrentPolicy,
    resolve_output_current_policy,
    assess_output_current,
    verified_mining_pause,
    bm1370_pll_clock,
    clock_matches,
)


def gamma_info(**updates):
    result = {
        "macAddr": "00:00:5E:00:53:AB",
        "ASICModel": "BM1370",
        "boardVersion": "601",
        "version": "v2.14.2",
        "frequency": 525,
        "actualFrequency": 525,
        "coreVoltage": 1150,
        "coreVoltageActual": 1142,
        "hashRate": 1080,
        "expectedHashrate": 1070,
        "temp": 52,
        "power": 19,
        "current": 12000,
        "voltage": 5200,
        "fanspeed": 60,
        "fanrpm": 5000,
        "miningPaused": False,
    }
    result.update(updates)
    return result


class CapabilityRegistryTests(unittest.TestCase):
    def test_emergency_pause_is_scoped_to_verified_build_and_board(self):
        for firmware in ("v2.15.3", "v2.15.4"):
            self.assertTrue(verified_mining_pause(gamma_info(version=firmware)))
        for change in ({"version": "v2.16.0rc0"}, {"version": "v2.15.4-rc"},
                       {"boardVersion": "603", "version": "v2.15.4"},
                       {"version": "v2.15.4", "miningPaused": None}):
            self.assertFalse(verified_mining_pause(gamma_info(**change)))

    def test_bm1370_clock_mapping_confirms_physical_pll_steps(self):
        for requested, reported in ((605, 606.25), (620, 618.75), (630, 631.25),
                                    (645, 643.75), (655, 656.25), (705, 704.166687),
                                    (895, 895), (1000, 1000)):
            self.assertAlmostEqual(bm1370_pll_clock(requested), reported, places=3)
            self.assertTrue(clock_matches(requested, reported, gamma601=True))
        self.assertFalse(clock_matches(605, 606.25, gamma601=False))
        self.assertFalse(clock_matches(605, 603.75, gamma601=True))
        for requested in range(525, 1201, 5):
            actual = bm1370_pll_clock(requested)
            self.assertTrue(clock_matches(requested, actual, gamma601=True))
            self.assertFalse(clock_matches(requested - 5, actual, gamma601=True))
            self.assertFalse(clock_matches(requested + 5, actual, gamma601=True))

    def test_current_units_and_thresholds_are_board_specific(self):
        policy = resolve_output_current_policy(gamma_info())
        self.assertEqual(assess_output_current(gamma_info(current=23000), policy).current_a, 23.0)
        self.assertTrue(assess_output_current(gamma_info(current=25000), policy).pressure)
        self.assertTrue(assess_output_current(gamma_info(current=27000), policy).hard_fault)
        for changes in ({"boardVersion": "602"}, {"boardVersion": "999"},
                        {"ASICModel": "BM1366"}, {"version": "v3.0.0"}):
            self.assertIsNone(resolve_output_current_policy(gamma_info(**changes)))

    def test_current_missing_nonfinite_or_negative_fails_closed(self):
        for value in (None, float("nan"), float("inf"), -1, 0, True, "NaN"):
            info = gamma_info(current=value)
            policy = resolve_output_current_policy(info)
            self.assertFalse(assess_output_current(info, policy).valid)

    def test_verified_601_software_warning_tracks_trip_and_preserves_hard_guard(self):
        info = gamma_info(version="v2.15.4", maxPower=40)
        config = {"regulator_current_warning_a": 28.5, "regulator_current_hard_limit_a": 29.5}
        policy = resolve_output_current_policy(info, config)
        self.assertFalse(assess_output_current(dict(info, current=28499), policy).pressure)
        warning = assess_output_current(dict(info, current=28500), policy)
        self.assertTrue(warning.pressure)
        self.assertFalse(warning.hard_fault)
        self.assertTrue(assess_output_current(dict(info, current=29500), policy).hard_fault)
        for patch in ({"version": "v2.15.3"}, {"version": "v2.15.4-rc"}, {"maxPower": 45},
                      {"miningPaused": None}, {"maxPower": None}):
            self.assertEqual(resolve_output_current_policy({**info, **patch}, config).warning_a, 25)
        self.assertIsNone(resolve_output_current_policy(dict(info, boardVersion="602"), config))
        both = resolve_output_current_policy(info, dict.fromkeys(config, 30))
        self.assertEqual((both.warning_a, both.hard_limit_a), (30, 30))
        self.assertTrue(both.assess_amps(30).hard_fault)
        self.assertTrue(both.assess_amps(30).pressure)
        self.assertEqual(resolve_output_current_policy(info), OutputCurrentPolicy())

    def test_current_policy_cannot_raise_hardware_guards(self):
        policy = resolve_output_current_policy(gamma_info(), {
            "regulator_current_warning_a": 100, "regulator_current_hard_limit_a": 100,
        })
        self.assertEqual((policy.warning_a, policy.hard_limit_a), (25, 27))
        with self.assertRaises(ValueError):
            OutputCurrentPolicy(hard_limit_a=30.01)
        for version in ("v2.15.3", "2.15.4"):
            info = gamma_info(version=version)
            policy = resolve_output_current_policy(info, {"regulator_current_hard_limit_a": 30})
            self.assertEqual(policy.hard_limit_a, 30)
            self.assertTrue(policy.assess_amps(27).pressure)
            self.assertFalse(policy.assess_amps(29.99).hard_fault)
            self.assertTrue(policy.assess_amps(30).hard_fault)
            self.assertEqual(resolve_output_current_policy(info, {
                "regulator_current_hard_limit_a": 30.01,
            }).hard_limit_a, 27)
        self.assertEqual(resolve_output_current_policy(gamma_info(), {
            "regulator_current_hard_limit_a": 30,
        }).hard_limit_a, 27)
        context = capability_context(gamma_info())
        self.assertIsNotNone(resolve_output_current_policy(context))

    def test_gamma_601_active_capability_is_registered(self):
        assessment = assess_capability(
            gamma_info(),
            {"defaultFrequency": 525, "defaultVoltage": 1150},
            "active",
        )
        self.assertTrue(assessment.allowed)
        self.assertEqual(
            assessment.capability.capability_id,
            "bitaxe-gamma-600",
        )
        self.assertTrue(assessment.context["fingerprint"])

    def test_unknown_hardware_is_observe_only(self):
        info = gamma_info(ASICModel="BM9999", boardVersion="999")
        observe = assess_capability(info, {}, "observe")
        active = assess_capability(info, {}, "active")
        self.assertTrue(observe.allowed)
        self.assertTrue(observe.warnings)
        self.assertFalse(active.allowed)
        self.assertIn("unregistered", " ".join(active.reasons))

    def test_multi_asic_gamma_turbo_is_observe_only(self):
        info = gamma_info(boardVersion="801")
        self.assertIsNotNone(lookup_capability(info))
        active = assess_capability(
            info,
            {"defaultFrequency": 525, "defaultVoltage": 1150},
            "active",
        )
        self.assertFalse(active.allowed)
        self.assertIn("does not support active", " ".join(active.reasons))

    def test_control_fails_closed_when_critical_readback_is_missing(self):
        info = gamma_info()
        info.pop("coreVoltageActual")
        assessment = assess_capability(
            info,
            {"defaultFrequency": 525, "defaultVoltage": 1150},
            "commission",
        )
        self.assertFalse(assessment.allowed)
        self.assertIn("coreVoltageActual", " ".join(assessment.reasons))

    def test_unregistered_firmware_major_blocks_control(self):
        assessment = assess_capability(
            gamma_info(version="v3.0.0"),
            {"defaultFrequency": 525, "defaultVoltage": 1150},
            "active",
        )
        self.assertFalse(assessment.allowed)
        self.assertIn("firmware major 3", " ".join(assessment.reasons))

    def test_context_changes_with_firmware(self):
        first = capability_context(gamma_info(version="v2.14.2"))
        second = capability_context(gamma_info(version="v2.15.0"))
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])

    def test_version_parser_accepts_axeos_versions(self):
        self.assertEqual(parse_firmware_version("v2.14.2"), (2, 14, 2))
        self.assertEqual(parse_firmware_version("ESP-Miner 2.13"), (2, 13, 0))
        self.assertIsNone(parse_firmware_version("unknown"))


if __name__ == "__main__":
    unittest.main()
