import os
import tempfile
import unittest
from unittest import mock

import config
import headless


def configured_miner():
    miner = config._new_miner(
        "Gamma", "192.168.1.42", "Test Miner", "1C:DB:D4:55:A8:DC"
    )
    miner.update({
        "min_freq": 500,
        "max_freq": 700,
        "start_freq": 600,
        "min_volt": 1000,
        "max_volt": 1200,
        "start_volt": 1100,
        "max_temp": 70,
        "max_watts": 50,
        "max_vr_temp": 90,
        "enabled": True,
    })
    return miner


class HeadlessApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_config_file = config.CONFIG_FILE
        self.original_last_good = config._last_good_config
        config.CONFIG_FILE = os.path.join(self.temp_dir.name, "config.json")
        config._last_good_config = None
        current = config.get_default_config()
        current["miners"] = [configured_miner()]
        config.save_config(current)
        headless.app.config.update(TESTING=True)
        self.client = headless.app.test_client()

    def tearDown(self):
        config.CONFIG_FILE = self.original_config_file
        config._last_good_config = self.original_last_good
        self.temp_dir.cleanup()

    @mock.patch("headless.get_system_info")
    def test_unknown_miner_id_is_not_used_as_network_target(self, get_info):
        response = self.client.get("/api/miner-info/example.com")
        self.assertEqual(response.status_code, 404)
        get_info.assert_not_called()

    @mock.patch("headless.restart_bitaxe")
    def test_cross_site_control_request_is_rejected(self, restart):
        response = self.client.post(
            "/api/restart-miner/192.168.1.42",
            headers={"Origin": "https://attacker.example"},
        )
        self.assertEqual(response.status_code, 403)
        restart.assert_not_called()

    def test_invalid_add_target_and_oversized_scan_return_400(self):
        response = self.client.post(
            "/api/miners", json={"ip": "http://example.com/path"}
        )
        self.assertEqual(response.status_code, 400)

        response = self.client.post(
            "/api/scan",
            json={"start_ip": "10.0.0.1", "end_ip": "10.0.8.1"},
        )
        self.assertEqual(response.status_code, 400)

    def test_partial_global_update_preserves_miners(self):
        response = self.client.post("/api/settings", json={"voltage_step": 20})
        self.assertEqual(response.status_code, 200)
        updated = config.load_config()
        self.assertEqual(updated["voltage_step"], 20)
        self.assertEqual(len(updated["miners"]), 1)

    @mock.patch("headless._start_autotuning_workers")
    def test_start_route_uses_request_independent_worker_start(self, start_workers):
        start_workers.return_value = ("Autotuning started.", 200)

        response = self.client.post("/api/autotune/start")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["message"], "Autotuning started.")
        start_workers.assert_called_once_with()

    @mock.patch("headless._start_autotuning_workers")
    @mock.patch("headless.load_config")
    def test_headless_autostart_is_explicit_and_idempotent(
        self, load_config, start_workers
    ):
        load_config.return_value = {"headless_autostart_autotune": False}
        self.assertFalse(headless.start_headless_autotune_once())
        start_workers.assert_not_called()

        load_config.return_value = {"headless_autostart_autotune": True}
        start_workers.return_value = ("Autotuning started.", 200)
        self.assertTrue(headless.start_headless_autotune_once())

        start_workers.return_value = ("Autotuner is already running.", 400)
        self.assertTrue(headless.start_headless_autotune_once())

    @mock.patch("headless.get_hypertune_status")
    @mock.patch("headless.is_autotuning_active", return_value=True)
    def test_autotune_status_exposes_optimizer_state(self, _active, status):
        status.return_value = {
            "192.168.1.42": {
                "phase": "maximize",
                "role": "challenger",
                "champion": {"frequency_mhz": 1000, "voltage_mv": 1200},
            }
        }

        response = self.client.get("/api/autotune/status")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["active"])
        self.assertEqual(payload["miners"]["192.168.1.42"]["phase"], "maximize")

    @mock.patch("headless.get_system_info")
    def test_canonical_device_id_resolves_to_the_configured_host(self, get_info):
        get_info.return_value = {"hashRate": 1000}
        response = self.client.get("/api/miner-info/mac:1cdbd455a8dc")
        self.assertEqual(response.status_code, 200)
        get_info.assert_called_once_with("192.168.1.42")

    def test_firmware_capability_registry_is_exposed_read_only(self):
        response = self.client.get("/api/capabilities")
        self.assertEqual(response.status_code, 200)
        identifiers = {
            item["capability_id"]
            for item in response.get_json()["capabilities"]
        }
        self.assertIn("bitaxe-gamma-600", identifiers)
        self.assertIn("bitaxe-gamma-turbo-800", identifiers)

    @mock.patch("headless.get_hardened_profile_status")
    def test_hardened_profile_ledger_is_exposed_read_only(self, status):
        status.return_value = {
            "device_id": "mac:1cdbd455a8dc",
            "profile_count": 1,
            "best_profile": {
                "level": "restart_qualified",
                "point": {"frequency_mhz": 1000, "voltage_mv": 1250},
            },
        }
        response = self.client.get(
            "/api/hardened-profiles/mac:1cdbd455a8dc"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["profile_count"], 1)
        status.assert_called_once_with("mac:1cdbd455a8dc")

    def test_read_only_or_unknown_setting_is_rejected(self):
        response = self.client.post("/api/settings", json={"logs_dir": "C:/Windows"})
        self.assertEqual(response.status_code, 400)

    def test_saving_display_fields_preserves_tuning_fields(self):
        original = config.load_config()["miners"][0]
        response = self.client.post(
            "/api/miners/save",
            json={
                "miners": [{
                    "nickname": "Renamed",
                    "type": original["type"],
                    "ip": original["ip"],
                    "mac": original["mac"],
                }]
            },
        )
        self.assertEqual(response.status_code, 200)
        updated = config.load_config()["miners"][0]
        self.assertEqual(updated["nickname"], "Renamed")
        self.assertEqual(updated["start_freq"], 600)
        self.assertEqual(updated["start_volt"], 1100)
        self.assertTrue(updated["enabled"])

    def test_partial_display_save_does_not_delete_omitted_miners(self):
        current = config.load_config()
        current["miners"].append(
            config._new_miner(
                "Supra", "192.168.1.43", "Second Miner", "1C:DB:D4:55:A8:DD"
            )
        )
        config.save_config(current)
        original = current["miners"][0]

        response = self.client.post(
            "/api/miners/save",
            json={
                "miners": [{
                    "nickname": "Renamed",
                    "type": original["type"],
                    "ip": original["ip"],
                    "mac": original["mac"],
                }]
            },
        )

        self.assertEqual(response.status_code, 200)
        updated = config.load_config()["miners"]
        self.assertEqual(len(updated), 2)
        self.assertEqual(updated[1]["nickname"], "Second Miner")

    def test_open_web_ui_returns_configured_url_without_host_browser_side_effect(self):
        response = self.client.get("/api/open-web-ui/1C:DB:D4:55:A8:DC")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["url"], "http://192.168.1.42")

    @mock.patch("headless.clear_recovery_state")
    def test_clear_recovery_uses_only_the_configured_target(self, clear_state):
        clear_state.return_value = "cleared"
        response = self.client.post(
            "/api/recovery/clear/1C:DB:D4:55:A8:DC"
        )
        self.assertEqual(response.status_code, 200)
        clear_state.assert_called_once_with("192.168.1.42")

        response = self.client.post("/api/recovery/clear/example.com")
        self.assertEqual(response.status_code, 404)
        clear_state.assert_called_once()


if __name__ == "__main__":
    unittest.main()
