import copy
import errno
import json
import os
import tempfile
import unittest
from unittest import mock

import config


class ConfigIsolationMixin:
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_config_file = config.CONFIG_FILE
        self.original_last_good = config._last_good_config
        config.CONFIG_FILE = os.path.join(self.temp_dir.name, "config.json")
        config._last_good_config = None
        config.save_config(config.get_default_config())

    def tearDown(self):
        config.CONFIG_FILE = self.original_config_file
        config._last_good_config = self.original_last_good
        self.temp_dir.cleanup()


class HostValidationTests(unittest.TestCase):
    def test_regulator_current_limits_respect_firmware_defaults(self):
        expected = {"regulator_current_warning_a": 23.0, "regulator_current_hard_limit_a": 25.0}
        self.assertEqual(config.validate_global_settings(expected), expected)
        self.assertEqual(config.validate_device_policy_overrides(expected), expected)
        self.assertEqual(config.get_default_config()["regulator_current_hard_limit_a"], 27.0)
        upper = {"regulator_current_warning_a": 25, "regulator_current_hard_limit_a": 30}
        self.assertEqual(config.validate_global_settings(upper), upper)
        self.assertEqual(config.validate_device_policy_overrides(upper), upper)
        extended = {"regulator_current_warning_a": 27, "regulator_current_hard_limit_a": 28}
        self.assertEqual(config.validate_device_policy_overrides(extended), extended)
        with self.assertRaises(ValueError):
            config.validate_global_settings(extended)
        for warning in (27.01, 29, 30):
            per_miner = {"regulator_current_warning_a": warning, "regulator_current_hard_limit_a": 30}
            self.assertEqual(config.validate_device_policy_overrides(per_miner), per_miner)
            with self.assertRaises(ValueError):
                config.validate_global_settings(per_miner)
        with self.assertRaises(ValueError):
            config.validate_device_policy_overrides({"regulator_current_warning_a": 30.01})
        with self.assertRaises(ValueError):
            config.validate_device_policy_overrides({"regulator_current_warning_a": 29,
                                                     "regulator_current_hard_limit_a": 28})
        self.assertEqual(config.effective_config_for_miner(extended, {})["regulator_current_warning_a"], 25)
        local = config.effective_config_for_miner({}, {"policy_overrides": extended})
        self.assertEqual(local["regulator_current_warning_a"], 27)
        for updates in (
            {"regulator_current_warning_a": 25.1},
            {"regulator_current_hard_limit_a": 30.1},
            {"regulator_current_warning_a": 25, "regulator_current_hard_limit_a": 24},
            {"regulator_current_hard_limit_a": float("nan")},
            {"regulator_current_warning_a": False},
        ):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                config.validate_global_settings(updates)

    def test_timing_episode_budgets_cannot_be_unbounded(self):
        defaults = config.get_default_config()
        self.assertEqual(defaults["hypertune_timing_max_episode_seconds"], 1200)
        for settings in (
            {"hypertune_timing_max_episode_seconds": 1801},
            {"hypertune_timing_max_episode_voltage_steps": 11},
            {"hypertune_timing_domain_max_boost_mv": 51},
            {"hypertune_timing_domain_max_boost_mv": -1},
            {"hypertune_timing_qualification_window_seconds": 179},
            {"hypertune_timing_min_recovery_yield_ratio": .89},
            {"hypertune_timing_min_recovery_domain_ratio": .79},
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                config.validate_global_settings(settings)

    def test_domain_recovery_override_is_local_to_selected_miner(self):
        config_data = config.get_default_config()
        overrides = {
            "hypertune_timing_domain_max_boost_mv": 50,
            "hypertune_timing_max_episode_seconds": 1800,
            "hypertune_timing_max_episode_voltage_steps": 10,
        }
        selected = config.effective_config_for_miner(config_data, {"policy_overrides": overrides})
        other = config.effective_config_for_miner(config_data, {})
        self.assertEqual(selected["device_policy_overrides"], overrides)
        self.assertEqual(selected["hypertune_timing_max_voltage_boost_mv"], 25)
        self.assertEqual([other[k] for k in overrides], [0, 1200, 5])
        self.assertEqual([config_data[k] for k in overrides], [0, 1200, 5])

    def test_accepts_ipv4_and_dns_hostname(self):
        self.assertEqual(config.normalize_miner_host("192.168.1.42"), "192.168.1.42")
        self.assertEqual(config.normalize_miner_host("BitAxe.Local."), "bitaxe.local")

    def test_rejects_url_syntax_and_ipv6(self):
        for value in (
            "http://192.168.1.42",
            "192.168.1.42/api/system/info",
            "user@example.com",
            "example.com:8080",
            "::1",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                config.normalize_miner_host(value)

    def test_scan_range_is_ordered_and_bounded(self):
        start, end, count = config.validate_scan_range("192.168.1.1", "192.168.1.255")
        self.assertEqual(str(start), "192.168.1.1")
        self.assertEqual(str(end), "192.168.1.255")
        self.assertEqual(count, 255)
        with self.assertRaises(ValueError):
            config.validate_scan_range("192.168.1.10", "192.168.1.1")
        with self.assertRaises(ValueError):
            config.validate_scan_range("10.0.0.1", "10.0.8.1")

    def test_mac_normalization_rejects_extra_or_mixed_syntax(self):
        self.assertEqual(
            config._normalize_mac("00-00-5e-00-53-ab"),
            "00:00:5E:00:53:AB",
        )
        self.assertEqual(config._normalize_mac("xx00005e0053ab"), "")
        self.assertEqual(config._normalize_mac("00-00:5e-00-53-ab"), "")

    def test_canonical_identity_round_trips_without_nickname_or_ip(self):
        expected = "mac:00005e0053ab"
        self.assertEqual(
            config.canonical_device_id("00:00:5E:00:53:AB"),
            expected,
        )
        self.assertEqual(
            config.normalize_device_mac_reference(expected),
            "00:00:5E:00:53:AB",
        )
        self.assertEqual(config.device_identity_slug("00005e0053ab"), "00-00-5E-00-53-AB")


class BitcoinAddressValidationTests(unittest.TestCase):
    def test_accepts_mainnet_base58_bech32_and_bech32m(self):
        addresses = (
            "1BoatSLRHtKNngkdXEeobR76b53LETtpyT",
            "3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy",
            "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4",
            "bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqzk5jj0",
        )
        for address in addresses:
            with self.subTest(address=address):
                self.assertEqual(
                    config.normalize_bitcoin_mainnet_address(address),
                    address,
                )
        self.assertEqual(
            config.normalize_bitcoin_mainnet_address(
                "BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4"
            ),
            "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4",
        )

    def test_rejects_bad_checksums_testnet_and_mixed_case(self):
        invalid = (
            "1BoatSLRHtKNngkdXEeobR76b53LETtpyU",
            "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t5",
            "tb1qw508d6qejxtdg4y5r3zarvary0c5xw7kxpjzsx",
            "bc1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4",
            "bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqh2y7hd",
        )
        for address in invalid:
            with self.subTest(address=address), self.assertRaises(ValueError):
                config.normalize_bitcoin_mainnet_address(address)

    def test_btc_wallets_get_strict_validation_without_affecting_other_coins(self):
        wallets = config.validate_wallets([
            {"coin": "BCH2", "address": "project-specific-address"},
            {
                "coin": "BTC",
                "address": "BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4",
            },
        ])
        self.assertEqual(wallets[1]["address"], "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4")
        with self.assertRaises(ValueError):
            config.validate_wallets([{"coin": "BTC", "address": "bc1qexample"}])

    def test_managed_solo_setup_is_idempotent_and_preserves_custom_entries(self):
        current = config.get_default_config()
        current["wallets"] = [{"coin": "BCH2", "address": "bch-address"}]
        current["pool_groups"] = [{
            "name": "Custom Pool",
            "coin": "BCH2",
            "fee_pct": 1.0,
            "stratumURL": "custom.example.org",
            "stratumPort": 3333,
            "stratumUser": "custom-user",
        }]
        address = "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"

        wallets, groups = config.build_bitcoin_solo_setup(current, address)
        updated = dict(current, wallets=wallets, pool_groups=groups)
        wallets_again, groups_again = config.build_bitcoin_solo_setup(updated, address)

        self.assertEqual(wallets, wallets_again)
        self.assertEqual(groups, groups_again)
        self.assertEqual({wallet["coin"] for wallet in wallets}, {"BCH2", "BTC"})
        self.assertEqual(
            {group["name"] for group in groups},
            {"Custom Pool", *config.BITCOIN_SOLO_POOL_GROUP_NAMES},
        )
        braiins = next(group for group in groups if group["name"] == "Braiins Bitcoin Solo")
        self.assertEqual(braiins["stratumURL"], "solo.stratum.braiins.com")
        self.assertEqual(braiins["fallbackStratumURL"], "stratum.ckpool.org")
        self.assertEqual(braiins["fallbackStratumPort"], 3333)
        self.assertEqual(braiins["stratumUser"], "{wallet}")

    def test_managed_presets_install_reciprocal_independent_fallbacks(self):
        groups = config.validate_pool_groups(config.bitcoin_solo_pool_groups())
        for group, other in ((groups[0], groups[1]), (groups[1], groups[0])):
            with self.subTest(group=group["name"]):
                self.assertNotEqual(group["stratumURL"], group["fallbackStratumURL"])
                self.assertEqual(group["fallbackStratumURL"], other["stratumURL"])
                self.assertEqual(group["fallbackStratumPort"], other["stratumPort"])
                self.assertEqual(group["fallbackStratumUser"], "{wallet}")
                self.assertEqual(group["fallbackStratumPassword"], "x")

    def test_setup_refreshes_legacy_same_provider_and_blank_fallbacks(self):
        current = config.get_default_config()
        legacy = config.bitcoin_solo_pool_groups()
        legacy[0].update(fallbackStratumURL="solo.stratum.braiins.com", fallbackStratumPort=443)
        legacy[1].update(fallbackStratumURL="", fallbackStratumPort="",
                         fallbackStratumUser="", fallbackStratumPassword="")
        current["pool_groups"] = legacy
        _, groups = config.build_bitcoin_solo_setup(
            current, "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
        )
        self.assertEqual(groups, config.validate_pool_groups(config.bitcoin_solo_pool_groups()))


class ConfigPersistenceTests(ConfigIsolationMixin, unittest.TestCase):
    def test_save_falls_back_for_single_file_bind_mount(self):
        updated = config.get_default_config()
        updated["voltage_step"] = 25
        busy = OSError(errno.EBUSY, "busy mount point")

        with mock.patch("config.os.replace", side_effect=busy):
            config.save_config(updated)

        with open(config.CONFIG_FILE, "r", encoding="utf-8") as file:
            self.assertEqual(json.load(file)["voltage_step"], 25)

    def test_mutation_does_not_overwrite_corrupt_config(self):
        with open(config.CONFIG_FILE, "w", encoding="utf-8") as file:
            file.write("{not-json")

        with self.assertRaises(ValueError):
            config.mutate_config(lambda current: current.update({"voltage_step": 20}))

        with open(config.CONFIG_FILE, "r", encoding="utf-8") as file:
            self.assertEqual(file.read(), "{not-json")

    @mock.patch("config.requests.get")
    def test_scan_persists_new_ip_for_known_miner(self, request_get):
        miner = config._new_miner(
            "Gamma", "192.168.1.10", "Office", "00:00:5E:00:53:AB"
        )
        current = config.get_default_config()
        current["miners"] = [miner]
        config.save_config(current)

        response = mock.Mock(status_code=200)
        response.json.return_value = {
            "macAddr": "00:00:5E:00:53:AB",
            "model": "Gamma",
            "hostname": "bitaxe",
        }
        request_get.return_value = response

        newly_detected = config.detect_miners("192.168.1.20", "192.168.1.20")

        self.assertEqual(newly_detected, [])
        self.assertEqual(config.load_config()["miners"][0]["ip"], "192.168.1.20")
        request_get.assert_called_once_with(
            "http://192.168.1.20/api/system/info",
            timeout=1,
            allow_redirects=False,
        )

    def test_validate_tuning_settings_normalizes_and_checks_bounds(self):
        miner = {
            "ip": "bitaxe.local",
            "min_freq": "500",
            "max_freq": "700",
            "start_freq": "600",
            "min_volt": "1000",
            "max_volt": "1200",
            "start_volt": "1100",
            "max_temp": "70",
            "max_watts": "50",
        }
        normalized = config.validate_tuning_settings(miner)
        self.assertEqual(normalized["start_freq"], 600)
        self.assertEqual(normalized["max_watts"], 50.0)
        self.assertEqual(normalized["hard_max_watts"], "")

        miner["hard_max_watts"] = "45.5"
        normalized = config.validate_tuning_settings(miner)
        self.assertEqual(normalized["hard_max_watts"], 45.5)
        self.assertEqual(normalized["max_watts"], 45.5)
        self.assertEqual(config.exploration_power_limit(miner), 45.5)
        self.assertEqual(config.exploration_power_limit({"max_watts": 44, "hard_max_watts": "45"}), 44)
        with self.assertRaises(ValueError):
            config.validate_tuning_settings({**miner, "hard_max_watts": "0"})
        del miner["hard_max_watts"]

        miner["recovery_freq"] = "525"
        miner["recovery_volt"] = "1150"
        normalized = config.validate_tuning_settings(miner)
        self.assertEqual(normalized["recovery_freq"], 525)
        self.assertEqual(normalized["recovery_volt"], 1150)

        invalid = copy.deepcopy(miner)
        invalid["start_freq"] = "900"
        with self.assertRaisesRegex(ValueError, "start_freq"):
            config.validate_tuning_settings(invalid)

        invalid_recovery = copy.deepcopy(miner)
        invalid_recovery["recovery_freq"] = "900"
        with self.assertRaisesRegex(ValueError, "recovery_freq"):
            config.validate_tuning_settings(invalid_recovery)

    def test_load_adds_new_defaults_without_dropping_miners(self):
        minimal = {
            "voltage_step": 10,
            "miners": [config._new_miner("Gamma", "192.168.1.4", "Miner")],
        }
        with open(config.CONFIG_FILE, "w", encoding="utf-8") as file:
            json.dump(minimal, file)
        config._last_good_config = None

        loaded = config.load_config()

        self.assertTrue(loaded["flatline_detection_enabled"])
        self.assertTrue(loaded["crash_recovery_enabled"])
        self.assertTrue(loaded["recovery_safe_start_enabled"])
        self.assertTrue(loaded["hypertune_enabled"])
        self.assertFalse(loaded["headless_autostart_autotune"])
        self.assertFalse(loaded["headless_clear_recovery_lockout_on_startup"])
        self.assertEqual(loaded["hypertune_mode"], "observe")
        self.assertTrue(loaded["hypertune_structured_logging_enabled"])
        self.assertTrue(loaded["hypertune_efficiency_enabled"])
        self.assertTrue(loaded["hypertune_require_commission_for_active"])
        self.assertTrue(loaded["hypertune_auto_recommission_after_crash"])
        self.assertEqual(
            loaded["hypertune_auto_recommission_retry_seconds"], 1800
        )
        self.assertEqual(
            loaded["hypertune_auto_recommission_max_retry_seconds"], 21600
        )
        self.assertEqual(loaded["hypertune_challenger_confirmations"], 2)
        self.assertEqual(loaded["hypertune_commission_receipt_max_age_hours"], 168)
        self.assertEqual(loaded["hypertune_bridge_frequency_step_mhz"], 5)
        self.assertEqual(
            loaded["hypertune_efficiency_noninferiority_margin_pct"], 0.5
        )
        self.assertTrue(loaded["hypertune_maximum_soak_enabled"])
        self.assertTrue(
            loaded["hypertune_maximum_soak_require_restart_qualification"]
        )
        self.assertTrue(loaded["hypertune_incident_coalescing_enabled"])
        self.assertEqual(loaded["hypertune_incident_coalesce_seconds"], 3600)
        self.assertTrue(loaded["hypertune_daily_summary_enabled"])
        self.assertTrue(loaded["hypertune_cooling_pressure_enabled"])
        self.assertEqual(loaded["hypertune_cooling_pressure_fan_pct"], 90.0)
        self.assertEqual(
            loaded["hypertune_cooling_pressure_frequency_step_mhz"], 5
        )
        self.assertEqual(
            loaded["hypertune_cooling_pressure_voltage_step_mv"], 5
        )
        self.assertEqual(
            loaded["hypertune_cooling_pressure_extra_confirmations"], 1
        )
        self.assertEqual(
            loaded["hypertune_cooling_pressure_max_power_fraction"], 0.95
        )
        self.assertTrue(loaded["hypertune_timing_margin_enabled"])
        self.assertEqual(loaded["hypertune_timing_voltage_step_mv"], 5)
        self.assertEqual(loaded["hypertune_timing_max_voltage_boost_mv"], 25)
        self.assertEqual(loaded["hypertune_timing_min_domain_ratio"], 0.5)
        self.assertEqual(
            loaded["hypertune_timing_retry_max_cooldown_seconds"], 86400
        )
        self.assertEqual(
            loaded["hypertune_bridge_frontier_handoff_failures"], 2
        )
        self.assertEqual(loaded["hypertune_timing_settling_windows"], 2)
        self.assertTrue(loaded["hypertune_timing_aba_verification_enabled"])
        self.assertTrue(loaded["hardened_profiles_enabled"])
        self.assertEqual(loaded["hardened_profile_soak_hours"], 24.0)
        self.assertEqual(loaded["hardened_profile_required_restart_tests"], 2)
        self.assertFalse(
            loaded["hardened_profile_auto_restart_tests_enabled"]
        )
        self.assertTrue(loaded["hardened_profile_require_weather_match"])
        self.assertEqual(
            loaded["hardened_profile_restore_min_level"],
            "restart_qualified",
        )
        self.assertEqual(loaded["hypertune_cooling_profile"], "default")
        self.assertEqual(loaded["recovery_startup_soak_seconds"], 120)
        self.assertEqual(loaded["recovery_cooldown_seconds"], 1800)
        self.assertTrue(loaded["weather_tracking_enabled"])
        self.assertEqual(loaded["weather_provider"], "open_meteo")
        self.assertEqual(loaded["weather_country_code"], "US")
        self.assertEqual(loaded["recovery_policy_mode"], "adaptive")
        self.assertEqual(loaded["recovery_probation_release_step_mhz"], 5)
        self.assertIn("recovery_freq", loaded["miners"][0])
        self.assertIn("recovery_volt", loaded["miners"][0])
        self.assertEqual(len(loaded["miners"]), 1)

    def test_load_migrates_legacy_miner_identity_and_preserves_global_mode(self):
        legacy = config.get_default_config()
        legacy["hypertune_mode"] = "commission"
        legacy["miners"] = [
            {
                **config._new_miner(
                    "Gamma",
                    "192.168.1.4",
                    "Before Rename",
                    "00:00:5E:00:53:AB",
                ),
            }
        ]
        legacy["miners"][0].pop("device_id")
        legacy["miners"][0].pop("mode")
        legacy["miners"][0].pop("policy_overrides")
        config.save_config(legacy)

        loaded = config.load_config()

        self.assertEqual(loaded["miners"][0]["device_id"], "mac:00005e0053ab")
        self.assertEqual(loaded["miners"][0]["mode"], "commission")
        self.assertEqual(loaded["miners"][0]["policy_overrides"], {})

    def test_each_miner_gets_an_independent_mode_and_policy_overlay(self):
        global_config = config.get_default_config()
        first = config._new_miner(
            "Gamma", "192.168.1.10", "First", "AA:BB:CC:DD:EE:01"
        )
        second = config._new_miner(
            "Gamma", "192.168.1.11", "Second", "AA:BB:CC:DD:EE:02"
        )
        first.update(
            {
                "mode": "active",
                "policy_overrides": {
                    "hypertune_voltage_step_mv": 10,
                    "recovery_policy_mode": "shadow",
                    "hardened_profile_soak_hours": 12.0,
                },
            }
        )
        second.update(
            {
                "mode": "observe",
                "policy_overrides": {"hypertune_voltage_step_mv": 5},
            }
        )

        first_effective = config.effective_config_for_miner(global_config, first)
        second_effective = config.effective_config_for_miner(global_config, second)

        self.assertEqual(first_effective["hypertune_mode"], "active")
        self.assertEqual(first_effective["hypertune_voltage_step_mv"], 10)
        self.assertEqual(first_effective["recovery_policy_mode"], "shadow")
        self.assertEqual(first_effective["hardened_profile_soak_hours"], 12.0)
        self.assertEqual(second_effective["hypertune_mode"], "observe")
        self.assertEqual(second_effective["hypertune_voltage_step_mv"], 5)
        self.assertEqual(global_config["hypertune_voltage_step_mv"], 5)

    def test_enabled_miner_requires_mac_and_overrides_are_allowlisted(self):
        miner = config._new_miner("Gamma", "192.168.1.10", "No Identity")
        miner["enabled"] = True
        with self.assertRaisesRegex(ValueError, "valid MAC"):
            config.validate_miners([miner])

        miner["mac"] = "AA:BB:CC:DD:EE:01"
        miner["device_id"] = "mac:aabbccddee01"
        miner["policy_overrides"] = {"weather_postal_code": "83706"}
        with self.assertRaisesRegex(ValueError, "Unsupported per-device"):
            config.validate_miners([miner])

    def test_recovery_global_settings_are_validated(self):
        validated = config.validate_global_settings({
            "crash_recovery_enabled": True,
            "recovery_safe_start_enabled": True,
            "recovery_startup_soak_seconds": 120,
            "recovery_zero_hash_seconds": 30,
            "recovery_verify_seconds": 120,
            "recovery_cooldown_seconds": 1800,
            "recovery_min_input_voltage_mv": 4750,
            "recovery_min_hashrate_ratio": 0.5,
        })
        self.assertEqual(validated["recovery_zero_hash_seconds"], 30)
        self.assertEqual(validated["recovery_min_hashrate_ratio"], 0.5)

        with self.assertRaisesRegex(ValueError, "recovery_min_hashrate_ratio"):
            config.validate_global_settings({"recovery_min_hashrate_ratio": 1.5})

    def test_weather_and_adaptive_recovery_settings_are_validated(self):
        validated = config.validate_global_settings(
            {
                "weather_tracking_enabled": True,
                "weather_provider": "open_meteo",
                "weather_postal_code": "80202",
                "weather_country_code": "us",
                "weather_latitude": "",
                "weather_longitude": "",
                "weather_poll_seconds": 900,
                "weather_max_age_seconds": 3600,
                "recovery_policy_mode": "adaptive",
                "recovery_probation_healthy_windows": 3,
                "recovery_probation_release_step_mhz": 5,
                "recovery_environment_cooler_margin_c": 5.0,
            }
        )

        self.assertEqual(validated["weather_postal_code"], "80202")
        self.assertEqual(validated["weather_country_code"], "US")
        self.assertEqual(validated["weather_latitude"], "")
        self.assertEqual(validated["recovery_policy_mode"], "adaptive")

        with self.assertRaisesRegex(ValueError, "latitude and longitude"):
            config.validate_global_settings(
                {"weather_latitude": 39.7, "weather_longitude": ""}
            )
        with self.assertRaisesRegex(ValueError, "weather_country_code"):
            config.validate_global_settings({"weather_country_code": "USA"})
        with self.assertRaisesRegex(ValueError, "recovery_policy_mode"):
            config.validate_global_settings({"recovery_policy_mode": "unsafe"})

    def test_hypertune_global_settings_are_validated(self):
        validated = config.validate_global_settings({
            "hypertune_enabled": True,
            "headless_autostart_autotune": True,
            "headless_clear_recovery_lockout_on_startup": True,
            "hypertune_mode": "commission",
            "hypertune_efficiency_enabled": True,
            "hypertune_cooling_profile": "dual-fan summer",
            "hypertune_coarse_frequency_step_mhz": 25,
            "hypertune_challenger_confirmations": 2,
            "hypertune_qualification_windows": 3,
            "hypertune_noise_floor_pct": 0.5,
            "hypertune_efficiency_hashrate_tolerance_pct": 0.0,
            "hypertune_max_temperature_slope_c_per_min": 0.25,
            "hypertune_log_rotate_mb": 25,
            "hypertune_commission_confirmations": 2,
            "hypertune_require_commission_for_active": True,
            "hypertune_auto_recommission_after_crash": True,
            "hypertune_auto_recommission_retry_seconds": 1800,
            "hypertune_auto_recommission_max_retry_seconds": 21600,
            "hypertune_commission_receipt_max_age_hours": 168,
            "hypertune_bridge_frequency_step_mhz": 5,
            "hypertune_efficiency_noninferiority_margin_pct": 0.5,
            "hypertune_maximum_soak_enabled": True,
            "hypertune_maximum_soak_require_restart_qualification": True,
            "hypertune_incident_coalescing_enabled": True,
            "hypertune_incident_coalesce_seconds": 3600,
            "hypertune_incident_repeat_snapshot_every": 12,
            "hypertune_daily_summary_enabled": True,
            "hypertune_daily_summary_interval_seconds": 300,
            "hypertune_cooling_pressure_enabled": True,
            "hypertune_cooling_pressure_fan_pct": 90.0,
            "hypertune_cooling_pressure_frequency_step_mhz": 5,
            "hypertune_cooling_pressure_voltage_step_mv": 5,
            "hypertune_cooling_pressure_extra_confirmations": 1,
            "hypertune_cooling_pressure_max_power_fraction": 0.95,
            "hypertune_timing_margin_enabled": True,
            "hypertune_timing_voltage_step_mv": 5,
            "hypertune_timing_max_voltage_boost_mv": 25,
            "hypertune_timing_min_domain_ratio": 0.5,
            "hypertune_timing_max_power_fraction": 0.95,
            "hypertune_timing_retry_max_cooldown_seconds": 86400,
            "hypertune_timing_retry_backoff_multiplier": 4,
            "hypertune_bridge_frontier_handoff_failures": 2,
            "hypertune_timing_settling_windows": 2,
            "hypertune_timing_settling_max_temperature_slope_c_per_min": 0.75,
            "hypertune_timing_settling_max_vr_temperature_slope_c_per_min": 1,
            "hypertune_timing_thermal_regression_windows": 4,
            "hypertune_timing_aba_verification_enabled": True,
        })
        self.assertEqual(validated["hypertune_cooling_profile"], "dual-fan summer")
        self.assertTrue(validated["headless_autostart_autotune"])
        self.assertTrue(
            validated["headless_clear_recovery_lockout_on_startup"]
        )
        self.assertEqual(validated["hypertune_challenger_confirmations"], 2)
        self.assertEqual(validated["hypertune_mode"], "commission")
        self.assertEqual(validated["hypertune_timing_max_voltage_boost_mv"], 25)
        self.assertEqual(
            validated["hypertune_cooling_pressure_frequency_step_mhz"], 5
        )
        self.assertEqual(
            validated["hypertune_timing_retry_max_cooldown_seconds"], 86400
        )
        self.assertTrue(validated["hypertune_timing_aba_verification_enabled"])
        self.assertTrue(validated["hypertune_auto_recommission_after_crash"])
        self.assertEqual(
            validated["hypertune_auto_recommission_retry_seconds"], 1800
        )

        with self.assertRaisesRegex(ValueError, "hypertune_cooling_profile"):
            config.validate_global_settings({"hypertune_cooling_profile": "bad/profile"})
        with self.assertRaisesRegex(ValueError, "hypertune_noise_floor_pct"):
            config.validate_global_settings({"hypertune_noise_floor_pct": 30})
        with self.assertRaisesRegex(ValueError, "hypertune_mode"):
            config.validate_global_settings({"hypertune_mode": "maximum-danger"})
        with self.assertRaisesRegex(ValueError, "hypertune_timing_min_domain_ratio"):
            config.validate_global_settings(
                {"hypertune_timing_min_domain_ratio": 1.1}
            )
        with self.assertRaisesRegex(
            ValueError,
            "hypertune_cooling_pressure_max_power_fraction",
        ):
            config.validate_global_settings(
                {"hypertune_cooling_pressure_max_power_fraction": 1.1}
            )
        with self.assertRaisesRegex(
            ValueError,
            "hypertune_timing_thermal_regression_windows",
        ):
            config.validate_global_settings(
                {"hypertune_timing_thermal_regression_windows": 1}
            )
        with self.assertRaisesRegex(
            ValueError,
            "hypertune_timing_retry_max_cooldown_seconds",
        ):
            config.validate_global_settings(
                {
                    "hypertune_timing_retry_cooldown_seconds": 3600,
                    "hypertune_timing_retry_max_cooldown_seconds": 1800,
                }
            )

    def test_hardened_profile_settings_are_validated(self):
        validated = config.validate_global_settings(
            {
                "hardened_profiles_enabled": True,
                "hardened_profile_min_eligible_windows": 120,
                "hardened_profile_min_recent_eligible_windows": 3,
                "hardened_profile_soak_hours": 24,
                "hardened_profile_required_restart_tests": 2,
                "hardened_profile_auto_restart_tests_enabled": True,
                "hardened_profile_weather_guardband_c": 2,
                "hardened_profile_require_weather_match": True,
                "hardened_profile_restore_enabled": True,
                "hardened_profile_restore_min_level": "restart_qualified",
            }
        )
        self.assertTrue(
            validated["hardened_profile_auto_restart_tests_enabled"]
        )
        self.assertEqual(validated["hardened_profile_soak_hours"], 24.0)
        self.assertEqual(
            validated["hardened_profile_restore_min_level"],
            "restart_qualified",
        )

        with self.assertRaisesRegex(
            ValueError, "hardened_profile_restore_min_level"
        ):
            config.validate_global_settings(
                {"hardened_profile_restore_min_level": "trust-me"}
            )
        with self.assertRaisesRegex(
            ValueError, "hardened_profile_min_domain_ratio"
        ):
            config.validate_global_settings(
                {"hardened_profile_min_domain_ratio": 1.5}
            )


if __name__ == "__main__":
    unittest.main()


class PoolGroupValidationTests(unittest.TestCase):
    def valid_group(self, **updates):
        group = {
            "name": "BCH2 SoloPool",
            "stratumURL": "BCH2.SoloPool.org",
            "stratumPort": "8010",
            "stratumUser": "bitcoincashii:qq0example.worker1",
            "stratumPassword": "",
            "fallbackStratumURL": "",
            "fallbackStratumPort": "",
            "fallbackStratumUser": "",
            "fallbackStratumPassword": "",
        }
        group.update(updates)
        return group

    def test_valid_group_is_normalized(self):
        validated = config.validate_pool_groups([self.valid_group()])
        self.assertEqual(len(validated), 1)
        entry = validated[0]
        self.assertEqual(entry["stratumURL"], "bch2.solopool.org")
        self.assertEqual(entry["stratumPort"], 8010)
        self.assertEqual(entry["stratumUser"], "bitcoincashii:qq0example.worker1")
        self.assertEqual(entry["fallbackStratumURL"], "")
        self.assertEqual(entry["fallbackStratumPort"], "")

    def test_fallback_requires_host_when_other_fields_set(self):
        with self.assertRaises(ValueError):
            config.validate_pool_groups(
                [self.valid_group(fallbackStratumUser="other.worker")]
            )
        validated = config.validate_pool_groups([
            self.valid_group(
                fallbackStratumURL="backup.example.org",
                fallbackStratumPort=3333,
                fallbackStratumUser="other.worker",
            )
        ])
        self.assertEqual(validated[0]["fallbackStratumURL"], "backup.example.org")
        self.assertEqual(validated[0]["fallbackStratumPort"], 3333)

    def test_rejects_bad_host_port_user_and_duplicates(self):
        with self.assertRaises(ValueError):
            config.validate_pool_groups(
                [self.valid_group(stratumURL="stratum+tcp://pool.example:3333")]
            )
        with self.assertRaises(ValueError):
            config.validate_pool_groups([self.valid_group(stratumPort="70000")])
        with self.assertRaises(ValueError):
            config.validate_pool_groups([self.valid_group(stratumUser="")])
        with self.assertRaises(ValueError):
            config.validate_pool_groups([self.valid_group(name="")])
        with self.assertRaises(ValueError):
            config.validate_pool_groups(
                [self.valid_group(), self.valid_group(name="bch2 solopool")]
            )

    def test_rejects_non_list_and_too_many_groups(self):
        with self.assertRaises(ValueError):
            config.validate_pool_groups({"name": "x"})
        too_many = [
            self.valid_group(name=f"Group {i}")
            for i in range(config.MAX_POOL_GROUPS + 1)
        ]
        with self.assertRaises(ValueError):
            config.validate_pool_groups(too_many)


class PoolGroupFeeTests(unittest.TestCase):
    def group(self, name, fee=""):
        return {
            "name": name,
            "fee_pct": fee,
            "stratumURL": "pool.example.org",
            "stratumPort": 3333,
            "stratumUser": "addr.worker",
        }

    def test_fee_is_normalized_and_optional(self):
        validated = config.validate_pool_groups([self.group("A", "1.5%")])
        self.assertEqual(validated[0]["fee_pct"], 1.5)
        validated = config.validate_pool_groups([self.group("A", "")])
        self.assertEqual(validated[0]["fee_pct"], "")
        validated = config.validate_pool_groups([self.group("A", 0)])
        self.assertEqual(validated[0]["fee_pct"], 0.0)

    def test_invalid_fee_is_rejected(self):
        with self.assertRaises(ValueError):
            config.validate_pool_groups([self.group("A", "free")])
        with self.assertRaises(ValueError):
            config.validate_pool_groups([self.group("A", 101)])
        with self.assertRaises(ValueError):
            config.validate_pool_groups([self.group("A", -1)])

    def test_groups_are_sorted_lowest_fee_first_unknown_last(self):
        validated = config.validate_pool_groups([
            self.group("Expensive", 1.5),
            self.group("Mystery", ""),
            self.group("Cheap", 0.5),
            self.group("Middle", 1.0),
            self.group("Also Mystery", ""),
        ])
        self.assertEqual(
            [g["name"] for g in validated],
            ["Cheap", "Middle", "Expensive", "Also Mystery", "Mystery"],
        )


class WalletValidationTests(unittest.TestCase):
    def test_valid_wallets_are_normalized_and_sorted(self):
        validated = config.validate_wallets([
            {"coin": "ZEC", "address": "t1abcdef"},
            {"coin": "BCH2", "address": "bitcoincashii:qr2example"},
        ])
        self.assertEqual([w["coin"] for w in validated], ["BCH2", "ZEC"])
        self.assertEqual(validated[0]["address"], "bitcoincashii:qr2example")

    def test_rejects_duplicates_missing_fields_and_bad_addresses(self):
        with self.assertRaises(ValueError):
            config.validate_wallets([
                {"coin": "BCH2", "address": "a1"},
                {"coin": "bch2", "address": "a2"},
            ])
        with self.assertRaises(ValueError):
            config.validate_wallets([{"coin": "", "address": "a1"}])
        with self.assertRaises(ValueError):
            config.validate_wallets([{"coin": "BCH2", "address": ""}])
        with self.assertRaises(ValueError):
            config.validate_wallets([{"coin": "BCH2", "address": "has space"}])
        with self.assertRaises(ValueError):
            config.validate_wallets("not-a-list")

    def test_pool_groups_accept_and_normalize_coin(self):
        validated = config.validate_pool_groups([{
            "name": "A",
            "coin": "BCH2",
            "stratumURL": "pool.example.org",
            "stratumPort": 3333,
            "stratumUser": "{wallet}.worker",
        }])
        self.assertEqual(validated[0]["coin"], "BCH2")
        self.assertEqual(validated[0]["stratumUser"], "{wallet}.worker")


class AlertSettingsValidationTests(unittest.TestCase):
    def test_webhook_url_and_format_validation(self):
        validated = config.validate_global_settings({
            "alert_webhook_url": "https://ntfy.sh/mytopic",
            "alert_webhook_format": "ntfy",
            "alerts_enabled": True,
        })
        self.assertEqual(validated["alert_webhook_format"], "ntfy")
        self.assertEqual(validated["alert_webhook_url"], "https://ntfy.sh/mytopic")
        validated = config.validate_global_settings({"alert_webhook_url": ""})
        self.assertEqual(validated["alert_webhook_url"], "")
        with self.assertRaises(ValueError):
            config.validate_global_settings({"alert_webhook_url": "ftp://x.example"})
        with self.assertRaises(ValueError):
            config.validate_global_settings({"alert_webhook_url": "https://x y.example"})
        with self.assertRaises(ValueError):
            config.validate_global_settings({"alert_webhook_format": "email"})
