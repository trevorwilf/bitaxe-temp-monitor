import csv
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import autotune
import config
from hypertune import OperatingPoint


class CommissionReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.bounds = {
            "min_frequency_mhz": 1000,
            "max_frequency_mhz": 1200,
            "start_frequency_mhz": 1070,
            "min_voltage_mv": 1175,
            "max_voltage_mv": 1340,
            "start_voltage_mv": 1300,
        }
        self.system_info = {
            "ASICModel": "BM1370",
            "boardVersion": "601",
            "version": "v2.14.2",
        }

    def tearDown(self):
        self.temp_dir.cleanup()

    def receipt(self, now=1000.0):
        return autotune._build_commission_receipt(
            {
                "outcome": "passed",
                "attached_point": {"frequency_mhz": 525, "voltage_mv": 1150},
                "anchor_point": {"frequency_mhz": 530, "voltage_mv": 1150},
                "trial_direction": "up",
                "completed_trials": 2,
                "successful_trials": 2,
                "required_confirmations": 2,
            },
            configured_bounds=self.bounds,
            recovery_point=OperatingPoint(525, 1150),
            system_info=self.system_info,
            session_id="commission-test",
            now=now,
        )

    def test_passed_receipt_round_trips_and_authorizes_anchor(self):
        path = os.path.join(self.temp_dir.name, "receipt.json")
        saved, _ = autotune._save_commission_receipt(path, self.receipt())
        loaded, error = autotune._load_commission_receipt(path)
        anchor, reasons = autotune._validate_commission_receipt(
            loaded,
            configured_bounds=self.bounds,
            recovery_point=OperatingPoint(525, 1150),
            runtime_max_frequency=575,
            system_info=self.system_info,
            max_age_hours=168,
            now=1001.0,
        )

        self.assertTrue(saved)
        self.assertIsNone(error)
        self.assertEqual(anchor, OperatingPoint(530, 1150))
        self.assertEqual(reasons, [])

    def test_receipt_fails_closed_after_bound_change_or_recovery_cap(self):
        receipt = self.receipt()
        changed_bounds = dict(self.bounds, max_frequency_mhz=1100)
        anchor, reasons = autotune._validate_commission_receipt(
            receipt,
            configured_bounds=changed_bounds,
            recovery_point=OperatingPoint(525, 1150),
            runtime_max_frequency=525,
            system_info=self.system_info,
            max_age_hours=168,
            now=1001.0,
        )

        self.assertIsNone(anchor)
        self.assertIn("tuning bounds changed after commissioning", reasons)
        self.assertIn("commissioned anchor exceeds the recovery runtime cap", reasons)

    def test_receipt_is_invalidated_by_a_later_crash(self):
        receipt = self.receipt(now=1_000.0)
        anchor, reasons = autotune._validate_commission_receipt(
            receipt,
            configured_bounds=self.bounds,
            recovery_point=OperatingPoint(525, 1150),
            runtime_max_frequency=1200,
            system_info=self.system_info,
            max_age_hours=168,
            latest_recovery_failure_epoch=1_001.0,
            now=1_002.0,
        )

        self.assertIsNone(anchor)
        self.assertIn(
            "a crash occurred after this commissioning receipt was issued", reasons
        )

    def test_receipt_is_invalidated_by_a_firmware_capability_change(self):
        receipt = self.receipt()
        anchor, reasons = autotune._validate_commission_receipt(
            receipt,
            configured_bounds=self.bounds,
            recovery_point=OperatingPoint(525, 1150),
            runtime_max_frequency=1200,
            system_info=dict(self.system_info, version="v2.15.0"),
            max_age_hours=168,
            now=1001.0,
        )

        self.assertIsNone(anchor)
        self.assertIn(
            "device firmware/capability context changed after commissioning",
            reasons,
        )

    def test_only_matching_crash_invalidation_allows_automatic_recommission(self):
        invalidated = {
            "version": 2,
            "issued_at_epoch": 1_000.0,
            "outcome": "invalidated",
            "reason": "Active authorization revoked after a crash",
            "crash_reason": "regulator_off",
        }

        eligible, reason = autotune._auto_recommission_eligible(
            invalidated,
            latest_recovery_failure_epoch=1_000.01,
        )
        self.assertTrue(eligible)
        self.assertIn("matches", reason)

        for changed, expected_reason in (
            (None, "no crash-invalidated"),
            ({**invalidated, "outcome": "pending"}, "not invalidated by crash"),
            (
                {**invalidated, "reason": "operator requested recommission"},
                "not created by Active crash recovery",
            ),
            ({**invalidated, "crash_reason": ""}, "does not identify"),
        ):
            eligible, reason = autotune._auto_recommission_eligible(
                changed,
                latest_recovery_failure_epoch=1_000.01,
            )
            self.assertFalse(eligible)
            self.assertIn(expected_reason, reason)

        eligible, reason = autotune._auto_recommission_eligible(
            invalidated,
            latest_recovery_failure_epoch=2_000.0,
        )
        self.assertFalse(eligible)
        self.assertIn("does not match", reason)

    def test_automatic_recommission_retry_backoff_is_bounded(self):
        delays = [
            autotune._auto_recommission_retry_delay(
                attempt,
                base_seconds=300,
                maximum_seconds=1_200,
            )
            for attempt in range(1, 7)
        ]

        self.assertEqual(delays, [300, 600, 1_200, 1_200, 1_200, 1_200])

    def test_version_one_receipt_remains_strictly_compatible_during_migration(self):
        receipt = self.receipt()
        receipt["version"] = 1
        receipt.pop("device_id", None)
        receipt["device_context"] = {
            "asic_model": "BM1370",
            "board_version": "601",
            "firmware_version": "v2.14.2",
        }

        anchor, reasons = autotune._validate_commission_receipt(
            receipt,
            configured_bounds=self.bounds,
            recovery_point=OperatingPoint(525, 1150),
            runtime_max_frequency=1200,
            system_info=self.system_info,
            max_age_hours=168,
            device_id="mac:aabbccddeeff",
            now=1001.0,
        )

        self.assertEqual(anchor, OperatingPoint(530, 1150))
        self.assertEqual(reasons, [])

    def test_live_crash_is_attributed_to_requested_not_collapsed_actual_point(self):
        frequency, voltage, actual = autotune._failed_requested_point(
            {
                "frequency": 625,
                "actualFrequency": 50,
                "coreVoltage": 1150,
                "coreVoltageActual": 25,
            },
            625,
            1150,
        )

        self.assertEqual(frequency, 625)
        self.assertEqual(voltage, 1150)
        self.assertEqual(actual, {"frequency_mhz": 50.0, "voltage_mv": 25.0})

    def test_active_can_reattach_to_healthy_live_bridge_point_without_a_write(self):
        info = {
            **self.system_info,
            "frequency": 575,
            "actualFrequency": 575,
            "coreVoltage": 1175,
            "coreVoltageActual": 1167,
            "hashRate": 1180,
            "hashRate_1m": 1175,
            "power": 21.1,
            "voltage": 5289,
            "temp": 53,
            "vrTemp": 58,
            "fanspeed": 40,
            "fanrpm": 4700,
            "miningPaused": False,
        }

        point, reasons = autotune._validate_live_active_bridge_point(
            info,
            commissioned_anchor=OperatingPoint(530, 1150),
            configured_bounds=self.bounds,
            runtime_max_frequency=575,
            recovery_policy=autotune.RecoveryPolicy(),
            max_temperature_c=70,
            max_power_w=30,
            max_vr_temperature_c=85,
        )

        self.assertEqual(point, OperatingPoint(575, 1175))
        self.assertEqual(reasons, [])

    def test_active_live_reattach_cannot_bypass_the_optimization_floor(self):
        info = {
            **self.system_info,
            "frequency": 1000,
            "actualFrequency": 1000,
            "coreVoltage": 1250,
            "coreVoltageActual": 1242,
            "hashRate": 2050,
            "hashRate_1m": 2040,
            "power": 25,
            "voltage": 5289,
            "temp": 55,
            "vrTemp": 60,
            "fanspeed": 45,
            "fanrpm": 4800,
            "miningPaused": False,
        }

        point, reasons = autotune._validate_live_active_bridge_point(
            info,
            commissioned_anchor=OperatingPoint(530, 1150),
            configured_bounds=self.bounds,
            runtime_max_frequency=1200,
            recovery_policy=autotune.RecoveryPolicy(),
            max_temperature_c=70,
            max_power_w=30,
            max_vr_temperature_c=85,
        )

        self.assertIsNone(point)
        self.assertIn("live point is already inside the optimization range", reasons)


class MacIdentityMigrationTests(unittest.TestCase):
    def test_nickname_keyed_state_is_copied_once_to_mac_only_paths(self):
        with tempfile.TemporaryDirectory() as logs_dir:
            mac = "1C:DB:D4:55:A8:DC"
            slug = "1C-DB-D4-55-A8-DC"
            legacy = os.path.join(
                logs_dir,
                f"timing-margin-state-Old_Name-{slug}.json",
            )
            with open(legacy, "w", encoding="utf-8") as handle:
                handle.write('{"marker": "legacy"}\n')

            migrations = autotune._migrate_mac_identity_state(logs_dir, mac)
            canonical = autotune._timing_margin_state_path(
                "Renamed", mac, logs_dir
            )

            self.assertTrue(os.path.exists(legacy))
            self.assertTrue(os.path.exists(canonical))
            self.assertEqual(
                autotune._timing_margin_state_path("Another Name", mac, logs_dir),
                canonical,
            )
            self.assertEqual(len(migrations), 1)
            with open(canonical, "r", encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["marker"], "legacy")

            with open(legacy, "w", encoding="utf-8") as handle:
                handle.write('{"marker": "newer legacy"}\n')
            self.assertEqual(
                autotune._migrate_mac_identity_state(logs_dir, mac),
                [],
            )
            with open(canonical, "r", encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["marker"], "legacy")


class SafeStartBridgeTests(unittest.TestCase):
    def test_recovery_cap_produces_a_truthful_no_op(self):
        candidate = autotune._next_bridge_frequency(575, 1000, 575, 5)
        note = autotune._bridge_cap_hold_note("192.0.2.10", 575, 1000)

        self.assertEqual(candidate, 575)
        self.assertIn("holding at the recovery runtime cap (575MHz)", note)
        self.assertIn("1000MHz optimization floor", note)
        self.assertNotIn("increasing", note.lower())

    def test_bridge_advances_only_by_the_configured_bounded_step(self):
        self.assertEqual(autotune._next_bridge_frequency(575, 1000, 1200, 5), 580)
        self.assertEqual(autotune._next_bridge_frequency(995, 1000, 1200, 10), 1000)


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
        self.system_info_patch = mock.patch(
            "autotune.get_system_info",
            return_value={
                "macAddr": "1C:DB:D4:55:A8:DC",
                "ASICModel": "BM1370",
                "boardVersion": "601",
                "version": "v2.14.2",
                "frequency": 550,
                "actualFrequency": 550,
                "coreVoltage": 1050,
                "coreVoltageActual": 1042,
                "hashRate": 1100,
                "expectedHashrate": 1100,
                "temp": 50,
                "power": 20,
                "voltage": 5200,
                "fanspeed": 50,
                "fanrpm": 5000,
                "miningPaused": False,
            },
        )
        self.asic_info_patch = mock.patch(
            "autotune.get_asic_info",
            return_value={"defaultFrequency": 525, "defaultVoltage": 1150},
        )
        self.get_system_info = self.system_info_patch.start()
        self.get_asic_info = self.asic_info_patch.start()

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
        self.asic_info_patch.stop()
        self.system_info_patch.stop()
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

    @mock.patch("autotune.apply_system_settings")
    def test_apply_best_uses_external_cooling_policy(self, apply_settings):
        current = config.load_config()
        current["miners"][0]["policy_overrides"] = {"fan_telemetry_enabled": False}
        config.save_config(current)
        self.get_system_info.return_value.pop("fanspeed")
        self.get_system_info.return_value.pop("fanrpm")
        apply_settings.return_value = (True, "applied")

        result = autotune.apply_best_settings_for_all()

        self.assertEqual(len(result["applied"]), 1, result)
        apply_settings.assert_called_once()

    @mock.patch("autotune.apply_system_settings")
    def test_apply_best_sound_skips_external_cooling(self, apply_settings):
        current = config.load_config()
        current["autotune_goal"] = "sound"
        current["miners"][0]["policy_overrides"] = {"fan_telemetry_enabled": False}
        config.save_config(current)

        result = autotune.apply_best_settings_for_all()

        apply_settings.assert_not_called()
        self.assertEqual(result["applied"], [])
        self.assertIn("sound optimization requires fan telemetry", result["skipped"][0]["reason"])

    @mock.patch("autotune.apply_system_settings")
    def test_apply_best_fails_closed_for_unregistered_hardware(self, apply_settings):
        self.get_system_info.return_value.update(
            {"ASICModel": "UNREVIEWED", "boardVersion": "999"}
        )

        result = autotune.apply_best_settings_for_all()

        apply_settings.assert_not_called()
        self.assertEqual(result["applied"], [])
        self.assertIn(
            "firmware capability registry",
            result["skipped"][0]["reason"],
        )

    @mock.patch("autotune.apply_system_settings")
    def test_apply_best_cannot_bypass_persisted_recovery_constraint(
        self, apply_settings
    ):
        state_path, event_path = autotune.recovery_paths(
            self.logs_dir,
            "Test Miner",
            "1C:DB:D4:55:A8:DC",
        )
        tracker = autotune.RecoveryTracker(
            autotune.RecoveryPolicy(
                cooldown_seconds=0,
                quarantine_seconds=3600,
                policy_mode="adaptive",
            ),
            configured_max_frequency=700,
            safe_frequency=500,
            safe_voltage=1000,
            state_path=state_path,
            event_path=event_path,
        )
        tracker.record_crash(
            autotune.CrashSignal("regulator_off", "test"),
            650,
            1150,
            {},
        )

        result = autotune.apply_best_settings_for_all()

        apply_settings.assert_not_called()
        self.assertEqual(result["applied"], [])
        self.assertIn("recovery policy", result["skipped"][0]["reason"])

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

    def test_selector_prefers_repeated_profile_over_single_lucky_window(self):
        with open(self.csv_path, "w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=autotune.CSV_FIELDS)
            writer.writeheader()
            for hashrate in (1190, 1200, 1210):
                writer.writerow({
                    "requested_frequency_mhz": 650,
                    "requested_voltage_mv": 1150,
                    "frequency_mhz": 649.5,
                    "voltage_mv": 1148,
                    "hashrate_median_ghs": hashrate,
                    "hashrate_ghs": hashrate,
                    "joules_per_th": 20,
                    "error_pct": 0.1,
                })
            writer.writerow({
                "requested_frequency_mhz": 700,
                "requested_voltage_mv": 1200,
                "frequency_mhz": 699.5,
                "voltage_mv": 1198,
                "hashrate_median_ghs": 1500,
                "hashrate_ghs": 1500,
                "joules_per_th": 22,
                "error_pct": 0.1,
            })

        best = autotune._select_best_settings_from_metrics_csv(self.csv_path)

        self.assertEqual(best["frequency_mhz"], 650)
        self.assertEqual(best["visits"], 3)

    def test_efficiency_selector_preserves_maximum_hashrate_floor(self):
        with open(self.csv_path, "w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=autotune.CSV_FIELDS)
            writer.writeheader()
            for _ in range(2):
                writer.writerow({
                    "frequency_mhz": 650,
                    "voltage_mv": 1150,
                    "hashrate_ghs": 1200,
                    "joules_per_th": 20,
                    "error_pct": 0.1,
                })
                writer.writerow({
                    "frequency_mhz": 500,
                    "voltage_mv": 1050,
                    "hashrate_ghs": 900,
                    "joules_per_th": 12,
                    "error_pct": 0.1,
                })

        best = autotune._select_best_settings_from_metrics_csv(
            self.csv_path,
            goal="efficiency",
            efficiency_hashrate_tolerance_pct=0.5,
        )

        self.assertEqual(best["frequency_mhz"], 650)


class ObservationSummaryTests(unittest.TestCase):
    def test_summary_exposes_robust_hashrate_and_leading_slopes(self):
        samples = []
        for index, hashrate in enumerate((2000, 1990, 2010, 1980, 2020)):
            samples.append({
                "ts": index * 5,
                "temp": 50 + index * 0.1,
                "asic_temp": 50 + index * 0.1,
                "vr_temp": 70 + index * 0.05,
                "hash_rate": hashrate,
                "power": 40 + index * 0.02,
                "fan_speed": 100,
                "fan_rpm": 7000,
                "fan_auto": False,
                "frequency": 1100,
                "core_voltage": 1290,
                "input_voltage_mv": 5000 - index,
                "expected_hashrate": 2240,
                "shares_accepted": index,
                "shares_rejected": 0,
                "error_pct": 0.01,
                "domains": [500, 500, 500, 500],
                "weather_valid": index < 4,
                "outdoor_temperature_c": 25 + index * 0.05 if index < 4 else None,
                "outdoor_humidity_pct": 35 if index < 4 else None,
                "outdoor_dew_point_c": 8 if index < 4 else None,
                "outdoor_apparent_temperature_c": 24 if index < 4 else None,
                "cloud_cover_pct": 10 if index < 4 else None,
                "shortwave_radiation_w_m2": 600 if index < 4 else None,
                "wind_speed_kmh": 12 if index < 4 else None,
            })

        summary = autotune._summarize_observation(samples)
        evidence = autotune._build_tuning_observation(summary, 1100, 1290)

        self.assertEqual(summary["median_hash_rate"], 2000)
        self.assertGreater(summary["hashrate_mad"], 0)
        self.assertAlmostEqual(summary["asic_temp_slope_c_per_min"], 1.2, places=3)
        self.assertEqual(summary["min_input_voltage_mv"], 4996)
        self.assertEqual(summary["accepted_delta"], 4)
        self.assertEqual(evidence.point.frequency_mhz, 1100)
        self.assertAlmostEqual(evidence.hash_yield_per_mhz, 2000 / 1100)
        self.assertAlmostEqual(summary["weather_valid_ratio"], 0.8)
        self.assertAlmostEqual(evidence.outdoor_temperature_c, 25.075)
        self.assertAlmostEqual(evidence.outdoor_humidity_pct, 35)
        self.assertAlmostEqual(evidence.asic_outdoor_delta_c, 50.2 - 25.075)
        self.assertAlmostEqual(
            evidence.outdoor_temperature_slope_c_per_hour, 36.0, places=3
        )

    def test_summary_preserves_persistent_near_zero_domain_evidence(self):
        samples = []
        for index in range(6):
            samples.append(
                {
                    "ts": index * 5,
                    "temp": 53,
                    "asic_temp": 53,
                    "vr_temp": 65,
                    "hash_rate": 1350,
                    "power": 29,
                    "fan_speed": 75,
                    "fan_rpm": 7000,
                    "frequency": 895,
                    "core_voltage": 1167,
                    "input_voltage_mv": 5190,
                    "expected_hashrate": 1825,
                    "error_pct": 0.0,
                    "domains": [450, 445, 455, 0],
                }
            )

        summary = autotune._summarize_observation(samples)
        evidence = autotune._build_tuning_observation(summary, 895, 1175)

        self.assertEqual(summary["domain_spread_ratio"], 1.0)
        self.assertEqual(summary["domain_min_max_ratio"], 0.0)
        self.assertEqual(summary["collapsed_domain_indexes"], [3])
        self.assertEqual(summary["domain_near_zero_ratios"][3], 1.0)
        self.assertEqual(evidence.collapsed_domain_indexes, (3,))
        self.assertEqual(evidence.domain_hashrates_ghs[3], 0.0)


class LoggingBoundaryTests(unittest.TestCase):
    def test_metrics_write_failure_is_advisory(self):
        with mock.patch("autotune._ensure_parent_dir", side_effect=OSError("disk full")):
            written = autotune._append_metrics_to_csv(
                os.path.join("missing", "metrics.csv"),
                {"timestamp": "2026-01-01 00:00:00"},
            )

        self.assertFalse(written)

    def test_legacy_csv_is_migrated_with_correlation_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "metrics.csv")
            with open(path, "w", encoding="utf-8", newline="") as output:
                writer = csv.DictWriter(output, fieldnames=["timestamp", "hashrate_ghs"])
                writer.writeheader()
                writer.writerow({"timestamp": "old", "hashrate_ghs": 2000})

            self.assertTrue(
                autotune._append_metrics_to_csv(
                    path,
                    {
                        "timestamp": "new",
                        "timestamp_utc": "2026-01-01T00:00:00+00:00",
                        "session_id": "session-1",
                        "window_id": "window-1",
                        "trial_id": "trial-1",
                        "hashrate_ghs": 2100,
                    },
                )
            )

            with open(path, "r", encoding="utf-8", newline="") as source:
                rows = list(csv.DictReader(source))
            self.assertEqual(rows[0]["hashrate_ghs"], "2000")
            self.assertEqual(rows[1]["session_id"], "session-1")
            self.assertEqual(rows[1]["window_id"], "window-1")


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
