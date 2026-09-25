import copy
import unittest
from unittest import mock

import autotune
import config


class PoolSettingsCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.group = config.bitcoin_solo_pool_groups()[1]
        self.group["stratumUser"] = self.group["fallbackStratumUser"] = "test-payout.worker"
        self.info = {
            "stratumURL": "old.example.org", "primaryPoolIndex": 2, "secondaryPoolIndex": 4,
            "pools": [
                {"id": 0, "stratumURL": "untouched.example.org", "stratumUser": "other"},
                {"id": 2, "stratumURL": "old.example.org", "stratumPort": 3333,
                 "stratumUser": "old", "stratumPassword": "*****", "stratumProtocol": "SV1",
                 "stratumTLS": 0, "stratumSuggestedDifficulty": 1000,
                 "stratumDecodeCoinbase": True},
                {"id": 4, "stratumURL": "old-backup.example.org", "stratumPort": 443,
                 "stratumUser": "old", "stratumPassword": "*****", "stratumProtocol": "SV1",
                 "stratumTLS": 0, "stratumSuggestedDifficulty": 2000,
                 "stratumDecodeCoinbase": False},
            ],
        }

    def apply(self, before, after):
        with mock.patch("autotune.get_system_info", side_effect=[before, after]), \
                mock.patch("autotune.requests.patch") as patch:
            patch.return_value.is_redirect = False
            result = autotune.apply_pool_settings("192.168.1.42", self.group)
            return result, patch

    def updated_info(self):
        after = copy.deepcopy(self.info)
        for entry, prefix in ((after["pools"][1], "stratum"),
                              (after["pools"][2], "fallbackStratum")):
            for suffix in ("URL", "Port", "User"):
                entry["stratum" + suffix] = self.group[prefix + suffix]
        return after

    def test_indexed_api_preserves_slot_ids_options_and_unrelated_pools(self):
        before = copy.deepcopy(self.info)
        (ok, _), patch = self.apply(self.info, self.updated_info())
        self.assertTrue(ok)
        payload = patch.call_args.kwargs["json"]
        self.assertEqual(set(payload), {"pools"})
        self.assertEqual([p["id"] for p in payload["pools"]], [2, 4])
        for sent, original in zip(payload["pools"], self.info["pools"][1:]):
            for key in ("stratumProtocol", "stratumTLS", "stratumSuggestedDifficulty",
                        "stratumDecodeCoinbase"):
                self.assertEqual(sent[key], original[key])
            self.assertEqual(sent["stratumPassword"], "x")
            self.assertEqual(sent["stratumUser"], "test-payout.worker")
        self.assertNotEqual(payload["pools"][0]["stratumURL"], payload["pools"][1]["stratumURL"])
        self.assertEqual(self.info, before)

    def test_http_success_with_unchanged_settings_is_failure(self):
        (ok, message), _ = self.apply(self.info, self.info)
        self.assertFalse(ok)
        self.assertIn("restart skipped", message)

    def test_wrong_payout_readback_is_failure(self):
        after = self.updated_info()
        after["pools"][2]["stratumUser"] = "wrong-payout"
        (ok, _), _ = self.apply(self.info, after)
        self.assertFalse(ok)

    def test_failed_readback_is_failure(self):
        (ok, _), _ = self.apply(self.info, "Error fetching system info")
        self.assertFalse(ok)

    def test_invalid_slots_fail_without_writing(self):
        for overrides in ({"secondaryPoolIndex": 2}, {"pools": []}, {"pools": None},
                          {"primaryPoolIndex": True}, {"pools": [None]}):
            with self.subTest(overrides=overrides):
                (ok, _), patch = self.apply(dict(self.info, **overrides), self.info)
                self.assertFalse(ok)
                patch.assert_not_called()

    def test_unreadable_device_fails_without_writing(self):
        (ok, _), patch = self.apply("Error fetching system info", self.info)
        self.assertFalse(ok)
        patch.assert_not_called()

    def test_legacy_api_still_sends_flat_settings_and_checks_readback(self):
        after = {k: v for k, v in self.group.items() if "tratum" in k}
        (ok, _), patch = self.apply({"stratumURL": "old.example.org"}, after)
        self.assertTrue(ok)
        self.assertNotIn("pools", patch.call_args.kwargs["json"])
        self.assertEqual(patch.call_args.kwargs["json"]["fallbackStratumURL"],
                         "solo.stratum.braiins.com")

    def test_blank_password_preserves_indexed_masked_password(self):
        self.group["stratumPassword"] = self.group["fallbackStratumPassword"] = ""
        (ok, _), patch = self.apply(self.info, self.updated_info())
        self.assertTrue(ok)
        self.assertTrue(all(p["stratumPassword"] == "*****"
                            for p in patch.call_args.kwargs["json"]["pools"]))


if __name__ == "__main__":
    unittest.main()
