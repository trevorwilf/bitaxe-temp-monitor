import csv
import os
import tempfile
import threading
import unittest
from unittest import mock

import autotune
import config


class ApplyBestTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_config_file = config.CONFIG_FILE
        self.original_last_good = config._last_good_config
        config.CONFIG_FILE = os.path.join(self.temp_dir.name, "config.json")
        config._last_good_config = None

        self.logs_dir = os.path.join(self.temp_dir.name, "logs")
        os.makedirs(self.logs_dir)
        miner = config._new_miner(
            "Gamma", "192.168.1.42", "Test Miner", "1C:DB:D4:55:A8:DC"
        )
        miner.update({
            "min_freq": 500,
            "max_freq": 700,
            "start_freq": 550,
            "min_volt": 1000,
            "max_volt": 1200,
            "start_volt": 1050,
            "max_temp": 70,
            "max_watts": 50,
        })
        current = config.get_default_config()
        current["logs_dir"] = self.logs_dir
        current["miners"] = [miner]
        config.save_config(current)

        self.csv_path = autotune._metrics_csv_path(
            miner["nickname"], miner["mac"], self.logs_dir
        )
        with open(self.csv_path, "w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=autotune.CSV_FIELDS)
            writer.writeheader()
            writer.writerow({
                "frequency_mhz": 650,
                "voltage_mv": 1150,
                "hashrate_ghs": 1200,
                "joules_per_th": 20,
                "error_pct": 0.5,
            })

    def tearDown(self):
        config.CONFIG_FILE = self.original_config_file
        config._last_good_config = self.original_last_good
        self.temp_dir.cleanup()

    @mock.patch("autotune.apply_system_settings")
    def test_failed_hardware_write_is_not_persisted_as_start_profile(self, apply_settings):
        apply_settings.return_value = (False, "network failure")

        result = autotune.apply_best_settings_for_all()

        self.assertEqual(result["applied"], [])
        self.assertEqual(result["skipped"][0]["reason"], "settings update failed")
        miner = config.load_config()["miners"][0]
        self.assertEqual(miner["start_freq"], 550)
        self.assertEqual(miner["start_volt"], 1050)

    @mock.patch("autotune.apply_system_settings")
    def test_successful_hardware_write_updates_start_profile(self, apply_settings):
        apply_settings.return_value = (True, "applied")

        result = autotune.apply_best_settings_for_all()

        self.assertEqual(len(result["applied"]), 1)
        miner = config.load_config()["miners"][0]
        self.assertEqual(miner["start_freq"], 650)
        self.assertEqual(miner["start_volt"], 1150)

    def test_selector_excludes_profiles_over_configured_power_limit(self):
        with open(self.csv_path, "a", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=autotune.CSV_FIELDS)
            writer.writerow({
                "frequency_mhz": 700,
                "voltage_mv": 1200,
                "hashrate_ghs": 1400,
                "joules_per_th": 50,
                "error_pct": 0.5,
            })

        best = autotune._select_best_settings_from_metrics_csv(
            self.csv_path,
            max_watts=50,
        )

        self.assertEqual(best["frequency_mhz"], 650)

    def test_target_fallback_prefers_closest_profile_before_efficiency(self):
        with open(self.csv_path, "w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=autotune.CSV_FIELDS)
            writer.writeheader()
            writer.writerow({
                "frequency_mhz": 500,
                "voltage_mv": 1000,
                "hashrate_ghs": 500,
                "joules_per_th": 10,
                "error_pct": 0.1,
            })
            writer.writerow({
                "frequency_mhz": 650,
                "voltage_mv": 1150,
                "hashrate_ghs": 900,
                "joules_per_th": 30,
                "error_pct": 0.1,
            })

        best = autotune._select_settings_near_target_hashrate_from_metrics_csv(
            self.csv_path,
            target_hashrate_ghs=1000,
        )

        self.assertEqual(best["frequency_mhz"], 650)


class StopEventTests(unittest.TestCase):
    def tearDown(self):
        with autotune._active_worker_lock:
            autotune._active_worker_events.clear()
            autotune._apply_best_active = False

    def test_stop_does_not_affect_a_later_event(self):
        old_event = threading.Event()
        autotune._register_worker(old_event)
        autotune.stop_autotuning()
        self.assertTrue(old_event.is_set())

        new_event = threading.Event()
        autotune._register_worker(new_event)
        self.assertFalse(new_event.is_set())
        self.assertTrue(autotune.is_autotuning_active())

    def test_apply_best_and_tuning_are_mutually_exclusive(self):
        worker_event = threading.Event()
        self.assertTrue(autotune._register_worker(worker_event))
        self.assertFalse(autotune._begin_apply_best())
        autotune._unregister_worker(worker_event)

        self.assertTrue(autotune._begin_apply_best())
        try:
            self.assertFalse(autotune._register_worker(threading.Event()))
            self.assertTrue(autotune.is_apply_best_active())
        finally:
            autotune._end_apply_best()

    def test_dead_worker_registration_is_pruned(self):
        worker_event = threading.Event()

        thread = threading.Thread(target=autotune._register_worker, args=(worker_event,))
        thread.start()
        thread.join()

        self.assertFalse(autotune.is_autotuning_active())
        with autotune._active_worker_lock:
            self.assertNotIn(worker_event, autotune._active_worker_events)


class ScalingTableTests(unittest.TestCase):
    def test_builtin_csv_loader_returns_sorted_numeric_rows(self):
        rows = autotune.load_scaling_table()
        self.assertGreater(len(rows), 1)
        self.assertIsInstance(rows[0]["frequency_(mhz)"], int)
        self.assertLess(rows[0]["frequency_(mhz)"], rows[-1]["frequency_(mhz)"])
        self.assertIsInstance(rows[0]["target_hashrate"], int)


if __name__ == "__main__":
    unittest.main()
