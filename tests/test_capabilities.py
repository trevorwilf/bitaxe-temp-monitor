import unittest

from capabilities import (
    assess_capability,
    capability_context,
    lookup_capability,
    parse_firmware_version,
)


def gamma_info(**updates):
    result = {
        "macAddr": "1C:DB:D4:55:A8:DC",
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
        "voltage": 5200,
        "fanspeed": 60,
        "fanrpm": 5000,
        "miningPaused": False,
    }
    result.update(updates)
    return result


class CapabilityRegistryTests(unittest.TestCase):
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
