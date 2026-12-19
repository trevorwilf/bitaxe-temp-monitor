import re
import unittest
from unittest.mock import patch

import config
import headless


class SettingsReferenceTests(unittest.TestCase):
    def setUp(self):
        self.client = headless.app.test_client()
        self.groups = headless._settings_reference()
        self.entries = [item for group in self.groups for item in group["entries"]]
        self.keys = {item["key"] for item in self.entries}

    def test_reference_covers_controls_and_per_device_rules(self):
        self.assertEqual(len(self.entries), len(self.keys))
        self.assertFalse(config.PER_DEVICE_POLICY_KEYS - self.keys)
        self.assertFalse(set(config.global_setting_constraints()) - self.keys)
        self.assertFalse(headless._MINER_FIELDS - self.keys)
        dashboard = self.client.get("/").get_data(as_text=True)
        for field in re.findall(r'<(?:input|select|textarea)\b[^>]*?\bid="([^"]+)"', dashboard):
            key = field.removeprefix("gs-")
            self.assertIn(key, self.keys, field)
        for group in self.groups:
            self.assertTrue(group["source"])
            self.assertTrue(group["intro"])
        for item in self.entries:
            key = item["key"]
            self.assertIn(f'id="hint-{key}"', dashboard)
            self.assertTrue(item["title"] and item["tip"] and item["detail"], key)
            self.assertTrue(item.get("values") or key in config.global_setting_constraints(), key)

    def test_help_is_read_only_and_contains_every_anchor(self):
        with patch("headless.load_config", side_effect=AssertionError("private configuration read")), \
             patch("headless.get_system_info", side_effect=AssertionError("miner contacted")), \
             patch("headless.mutate_config", side_effect=AssertionError("unexpected write")):
            for path in ("/", "/help"):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
            guide = response.get_data(as_text=True)
            self.assertEqual(self.client.post("/help").status_code, 405)
        self.assertEqual(set(re.findall(r'<article id="([^"]+)"', guide)), self.keys)
        ids = re.findall(r'\bid="([^"]+)"', guide)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertNotIn("Undefined", guide)
        self.assertIn("25 A", guide)
        self.assertIn("30 A", guide)

    def test_guide_uses_validator_metadata_and_defaults(self):
        with patch.dict(config._INTEGER_SETTINGS, {"frequency_step": (3, 678)}), \
             patch("headless.get_default_config", return_value={"frequency_step": 17}):
            guide = self.client.get("/help").get_data(as_text=True)
        entry = guide.split('<article id="frequency_step"', 1)[1].split("</article>", 1)[0]
        self.assertIn("3 to 678", entry)
        self.assertIn("<dd>17</dd>", entry)
        self.assertIn("Per-miner override", entry)
