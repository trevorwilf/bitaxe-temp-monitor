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
            "current": 13000,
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
            mac = "00:00:5E:00:53:AB"
            slug = "00-00-5E-00-53-AB"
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
        self.assertIn("cap rises or expires", note)
        self.assertNotIn("increasing", note.lower())

    def test_bridge_advances_only_by_the_configured_bounded_step(self):
        self.assertEqual(autotune._next_bridge_frequency(575, 1000, 1200, 5), 580)
        self.assertEqual(autotune._next_bridge_frequency(995, 1000, 1200, 10), 1000)


class CurrentWriteBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.info = {
            "ASICModel": "BM1370", "boardVersion": "601", "version": "v2.15.3",
            "macAddr": "AA:BB:CC:DD:EE:FF", "frequency": 930, "actualFrequency": 930,
            "coreVoltage": 1215, "coreVoltageActual": 1208, "hashRate": 1500,
            "current": 23000, "temp": 55, "vrTemp": 66, "power": 33,
            "voltage": 5200,
        }

    def test_current_ma_normalization_and_every_upward_axis(self):
        self.assertIsNone(autotune._upward_write_denial(self.info, 1220, 930))
        self.info["current"] = 25000
        for voltage, frequency in ((1220, 930), (1215, 935), (1220, 925)):
            with self.subTest(voltage=voltage, frequency=frequency):
                self.assertIn("current", autotune._upward_write_denial(self.info, voltage, frequency))
        self.assertIsNone(autotune._upward_write_denial(self.info, 1210, 925))

    def test_invalid_current_or_off_regulator_cannot_authorize_an_increase(self):
        for field, value in (("current", None), ("current", float("nan")),
                             ("current", -1), ("current", 27000),
                             ("hashRate", 0), ("coreVoltageActual", 0)):
            with self.subTest(field=field, value=value):
                info = dict(self.info, **{field: value})
                self.assertIsNotNone(autotune._upward_write_denial(info, 1220, 930))
                self.assertIsNone(autotune._upward_write_denial(info, 1150, 525))

    def test_small_setting_change_must_move_the_measured_axis(self):
        for changes in (dict(frequency=935), dict(coreVoltage=1220)):
            updated = dict(self.info, **changes)
            self.assertFalse(autotune._setting_matches(
                updated, updated["frequency"], updated["coreVoltage"], measured=True, previous=self.info))

    @mock.patch("autotune.requests.patch")
    @mock.patch("autotune.get_system_info")
    def test_rollback_cannot_raise_either_axis_after_a_new_read(self, get_info, patch):
        get_info.return_value = dict(self.info, frequency=900, coreVoltage=1200)
        for voltage, frequency in ((1215, 895), (1195, 905)):
            ok, _ = autotune.apply_system_settings("192.0.2.10", voltage, frequency, reduction_only=True)
            self.assertFalse(ok)
        patch.assert_not_called()

    def test_fault_aliases_block_mixed_reduction_with_voltage_increase(self):
        for field in ("power_fault", "powerFault", "hardware_fault", "hardwareFault",
                      "asicFault", "miningPaused", "overheat_mode"):
            with self.subTest(field=field):
                self.assertIsNotNone(autotune._upward_write_denial(
                    dict(self.info, **{field: "fault"}), 1220, 925))

    def test_unknown_hardware_does_not_inherit_gamma_current_units(self):
        unknown = dict(self.info, ASICModel="BM1366", boardVersion="201", current=None)
        self.assertIsNone(autotune._upward_write_denial(unknown, 1220, 930))

    def test_lower_configured_current_and_hard_power_limits_win(self):
        from capabilities import OutputCurrentPolicy
        self.assertIsNotNone(autotune._upward_write_denial(
            self.info, 1220, 930, OutputCurrentPolicy(22, 24)))
        self.assertIsNotNone(autotune._upward_write_denial(
            dict(self.info, power=45), 1220, 930, safety_limits={"hard_max_watts": 45}))

    def test_fresh_current_can_veto_a_previously_planned_coarse_step(self):
        for current, allowed in ((21000, 25), (23000, 10), (24500, 5)):
            live = dict(self.info, current=current)
            self.assertIsNone(autotune._upward_write_denial(
                live, 1215, 930 + allowed, safety_limits={"fine_step_mhz": 5}))
            self.assertIn("current", autotune._upward_write_denial(
                live, 1215, 935 + allowed, safety_limits={"fine_step_mhz": 5}))

    def test_fresh_measured_pair_and_connected_pool_required_to_increase(self):
        for update in (dict(actualFrequency=None), dict(actualFrequency=910),
                       dict(coreVoltageActual=1150), dict(stratumConnected=False)):
            with self.subTest(update=update):
                live = dict(self.info, **update)
                self.assertIsNotNone(autotune._upward_write_denial(live, 1215, 935))
                self.assertIsNone(autotune._upward_write_denial(live, 1150, 525))

    @mock.patch("autotune.requests.post")
    @mock.patch("autotune.get_system_info")
    def test_emergency_pause_requires_fresh_matching_device_and_breach(self, get_info, post):
        hot = dict(self.info, temp=67, miningPaused=False)
        mac = hot["macAddr"]
        fingerprint = autotune.capability_context(hot)["fingerprint"]
        policy = autotune.resolve_output_current_policy(hot)
        limits = dict(asic_c=65, vr_c=89, hard_power_w=45)
        for value in ("offline", dict(hot, macAddr="AA:BB:CC:DD:EE:01"), dict(hot, version="v2.15.4"),
                      dict(hot, temp=61), dict(hot, miningPaused=True), dict(hot, temp=None)):
            get_info.return_value = value
            self.assertIn("not dispatched", autotune._request_emergency_pause(
                "192.0.2.1", mac, fingerprint, policy, limits))
            post.assert_not_called()
        get_info.return_value = hot
        post.return_value.is_redirect = True
        self.assertIn("refused", autotune._request_emergency_pause(
            "192.0.2.1", mac, fingerprint, policy, limits))
        post.side_effect = autotune.requests.Timeout()
        self.assertIn("unavailable", autotune._request_emergency_pause(
            "192.0.2.1", mac, fingerprint, policy, limits))

    def test_pll_alias_must_agree_with_live_readback_on_gamma(self):
        point = dict(self.info, frequency=605, actualFrequency=606.25)
        self.assertTrue(autotune._setting_matches(point, 605, 1215, measured=True))
        for clock in (600, 603.75, 610):
            self.assertFalse(autotune._setting_matches(
                dict(point, actualFrequency=clock), 605, 1215, measured=True))

    def test_startup_recovery_registers_can_lead_real_clock_and_vcore(self):
        # A previous startup event recorded these requested and actual values
        # together and incorrectly declared the stock reduction complete.
        info = dict(self.info, frequency=525, coreVoltage=1150, actualFrequency=920,
                    coreVoltageActual=1212)
        for updated in ({}, {"actualFrequency": 525}, {"coreVoltageActual": 1142}):
            self.assertFalse(autotune._setting_matches(dict(info, **updated), 525, 1150, measured=True))
        settled = dict(info, actualFrequency=525, coreVoltageActual=1142)
        self.assertTrue(autotune._setting_matches(settled, 525, 1150, measured=True))

    def test_rollback_requires_reversal_on_each_axis_that_moved(self):
        old = autotune._setting_reference(self.info)
        moved = dict(self.info, frequency=935, coreVoltage=1220, actualFrequency=935)
        reference = autotune._reduction_reference(old, moved, OperatingPoint(930, 1215))
        self.assertEqual(reference["frequency"], 935)
        self.assertEqual(reference["coreVoltage"], 1215)
        self.assertFalse(autotune._setting_matches(
            dict(self.info, actualFrequency=935), 930, 1215, measured=True, previous=reference))
        self.assertTrue(autotune._setting_matches(self.info, 930, 1215, measured=True, previous=reference))

    def test_gamma_exploration_reference_survives_missing_max_power(self):
        for value in (None, "", 0, float("nan"), 120):
            self.assertEqual(autotune._exploration_budget(dict(self.info, maxPower=value), 45), 40)
        self.assertEqual(autotune._exploration_budget(dict(self.info, maxPower=35), 45), 35)
        self.assertEqual(autotune._exploration_budget(self.info, 33), 33)

    @mock.patch("autotune.requests.patch")
    @mock.patch("autotune.get_system_info")
    def test_fresh_read_and_identity_gate_precede_hardware_write(self, get_info, patch):
        get_info.return_value = self.info
        patch.return_value.is_redirect = False
        ok, _ = autotune.apply_system_settings("192.0.2.10", 1220, 930,
                                              expected_mac="AA:BB:CC:DD:EE:FF")
        self.assertTrue(ok)
        patch.assert_called_once()
        for change in ({"current": 25000}, {"macAddr": "00:00:00:00:00:01"},
                       {"hardwareFault": "overcurrent"}):
            patch.reset_mock()
            get_info.return_value = dict(self.info, **change)
            ok, _ = autotune.apply_system_settings("192.0.2.10", 1220, 930,
                                                  expected_mac="AA:BB:CC:DD:EE:FF")
            self.assertFalse(ok)
            patch.assert_not_called()

    @mock.patch("autotune.requests.get")
    def test_fault_capture_only_retains_allowlisted_diagnostic_values(self, get):
        get.return_value.is_redirect = False
        get.return_value.iter_content.return_value = [
            b"E (12) TPS546: Status: 0x4851\nI (13) TPS546: TPS546 IOUT Status: A0\n"
            b"E (14) TPS546: IOUT Overcurrent Fault\nI TPS546: password=secret\n"
            b"I stratum: wallet=private\n"]
        evidence = autotune._capture_regulator_fault_evidence("192.0.2.10")
        self.assertTrue(evidence["available"])
        self.assertTrue(evidence["historical_possible"])
        self.assertEqual(evidence["registers"], [
            {"register": "STATUS_WORD", "value_hex": "4851"},
            {"register": "STATUS_IOUT", "value_hex": "A0"}])
        self.assertEqual(evidence["fault_labels"], ["output_overcurrent_fault"])
        self.assertNotIn("secret", json.dumps(evidence))
        self.assertNotIn("private", json.dumps(evidence))
        get.return_value.close.assert_called_once()

    @mock.patch("autotune.requests.get", side_effect=autotune.requests.Timeout)
    def test_fault_capture_timeout_is_advisory(self, get):
        evidence = autotune._capture_regulator_fault_evidence("192.0.2.10")
        self.assertFalse(evidence["available"])


class CurrentAggregationTests(unittest.TestCase):
    def test_window_current_statistics_and_missing_values(self):
        samples = [{"ts": ts, "output_current_a": amps}
                   for ts, amps in ((0, 20), (60, 22), (120, 24))]
        stats = autotune._summarize_observation(samples)
        self.assertEqual(stats["output_current_a"], 22)
        self.assertEqual(stats["output_current_max_a"], 24)
        self.assertAlmostEqual(stats["output_current_p95_a"], 23.8)
        self.assertEqual(stats["output_current_slope_a_per_min"], 2)
        for invalid in (None, float("nan"), -1, 0):
            samples[1]["output_current_a"] = invalid
            stats = autotune._summarize_observation(samples)
            for field in ("output_current_a", "output_current_max_a", "output_current_p95_a",
                          "output_current_slope_a_per_min"):
                self.assertIsNone(stats[field])

    def test_observation_preserves_diagnostic_duration_and_missing_current(self):
        observation = autotune._build_tuning_observation(
            {"window_duration_seconds": 60, "window_kind": "diagnostic"}, 930, 1215)
        self.assertEqual(observation.window_kind, "diagnostic")
        self.assertEqual(observation.window_duration_seconds, 60)
        self.assertIsNone(observation.output_current_a)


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
            "Gamma", "192.168.1.42", "Test Miner", "00:00:5E:00:53:AB"
        )
        miner.update({
            "min_freq": 500,
            "max_freq": 700,
            "start_freq": 550,
            "min_volt": 1000,
            "max_volt": 1200,
            "start_volt": 1050,
            "max_temp": 70,
            "max_vr_temp": 90,
            "max_watts": 50,
        })
        current = config.get_default_config()
        current["logs_dir"] = self.logs_dir
        current["miners"] = [miner]
        config.save_config(current)
        self.system_info_patch = mock.patch(
            "autotune.get_system_info",
            return_value={
                "macAddr": "00:00:5E:00:53:AB",
                "ASICModel": "BM1370",
                "boardVersion": "601",
                "version": "v2.14.2",
                "frequency": 645,
                "actualFrequency": 645,
                "coreVoltage": 1150,
                "coreVoltageActual": 1142,
                "hashRate": 1100,
                "expectedHashrate": 1100,
                "temp": 50,
                "power": 20,
                "current": 13000,
                "vrTemp": 55,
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
        pause = mock.patch("autotune.time.sleep")
        pause.start()
        self.addCleanup(pause.stop)

        self.csv_path = autotune._metrics_csv_path(
            miner["nickname"], miner["mac"], self.logs_dir
        )
        self.seed_qualified_rows()

    def seed_qualified_rows(self):
        current = config.load_config()
        settings = config.effective_config_for_miner(current, current["miners"][0])
        live = self.get_system_info.return_value
        profile_context = autotune._metrics_context(
            live["macAddr"], autotune.capability_context(live), settings,
            autotune.resolve_output_current_policy(live, settings))
        with open(self.csv_path, "w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=autotune.CSV_FIELDS)
            writer.writeheader()
            self.row = {
                "frequency_mhz": 650,
                "voltage_mv": 1150,
                "hashrate_ghs": 1200,
                "joules_per_th": 20,
                "error_pct": 0.5,
                "window_kind": "qualification",
                "output_current_max_a": 19.5,
                "window_duration_seconds": 180,
                "window_end_epoch": time.time() - 200,
                "profile_context": profile_context,
                "profile_eligible": 1,
                "vr_temp_c": 55, "asic_temp_c": 50, "power_w": 24,
            }
            writer.writerows([self.row, dict(self.row, window_end_epoch=time.time())])

    def verified_readback(self):
        live = self.get_system_info.return_value
        at_target = dict(live, frequency=650, actualFrequency=650,
                         coreVoltage=1150, coreVoltageActual=1142)
        self.get_system_info.side_effect = [live, live, at_target, at_target]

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
        self.verified_readback()

        result = autotune.apply_best_settings_for_all()

        self.assertEqual(len(result["applied"]), 1)
        miner = config.load_config()["miners"][0]
        self.assertEqual(miner["start_freq"], 650)
        self.assertEqual(miner["start_volt"], 1150)

    @mock.patch("autotune.apply_system_settings", return_value=(True, "ack"))
    def test_missing_or_partial_readback_never_persists(self, apply_settings):
        live = self.get_system_info.return_value
        for change in ({}, {"frequency": 650}, {"coreVoltage": 1150},
                       {"frequency": 650, "coreVoltage": 1150, "actualFrequency": 550}):
            with self.subTest(change=change):
                self.get_system_info.side_effect = [live, dict(live, **change), live]
                with mock.patch("autotune.time.monotonic", side_effect=[0, 1, 31, 32]):
                    result = autotune.apply_best_settings_for_all()
                self.assertIn("unverified", result["skipped"][0]["reason"])
                self.assertEqual(config.load_config()["miners"][0]["start_freq"], 550)

    @mock.patch("autotune.apply_system_settings", return_value=(True, "ack"))
    def test_manual_rollback_cannot_claim_success_on_ack_alone(self, apply_settings):
        live = self.get_system_info.return_value
        hot = dict(live, frequency=650, actualFrequency=650, current=25500)
        ignored = dict(live, actualFrequency=650)
        self.get_system_info.side_effect = [live, hot, hot, ignored]
        with mock.patch("autotune.time.monotonic", side_effect=[0, 1, 2, 3, 34, 35]):
            result = autotune.apply_best_settings_for_all()
        self.assertIn("rollback unverified", result["skipped"][0]["reason"])
        self.assertEqual(config.load_config()["miners"][0]["start_freq"], 550)

    @mock.patch("autotune.apply_system_settings", return_value=(True, "ack"))
    def test_current_pressure_after_apply_requests_reduction(self, apply_settings):
        live = self.get_system_info.return_value
        hot = dict(live, frequency=650, actualFrequency=650, coreVoltage=1150, current=25500)
        self.get_system_info.side_effect = [live, hot, hot, live, live]
        result = autotune.apply_best_settings_for_all()
        self.assertFalse(result["applied"])
        self.assertIn("rollback verified", result["skipped"][0]["reason"])
        self.assertEqual(apply_settings.call_args.args[1:], (1150, 645))
        self.assertTrue(apply_settings.call_args.kwargs["reduction_only"])
        self.assertEqual(config.load_config()["miners"][0]["start_freq"], 550)

    @mock.patch("autotune.apply_system_settings")
    def test_rejects_unqualified_current_history(self, apply_settings):
        for change in ({"window_kind": "diagnostic"}, {"output_current_max_a": 25},
                       {"output_current_max_a": ""}, {"collapsed_domain_indexes": "[0]"},
                       {"power_w": 55}, {"vr_temp_c": 105}, {"asic_temp_c": ""},
                       {"profile_eligible": 0}, {"profile_context": "prior"},
                       {"window_duration_seconds": 60}, {"window_end_epoch": time.time() - 90000},
                       {"window_end_epoch": time.time() + 60}, {"window_end_epoch": self.row["window_end_epoch"]},
                       {"window_end_epoch": self.row["window_end_epoch"] + 100}):
            with self.subTest(change=change):
                with open(self.csv_path, "w", encoding="utf-8", newline="") as file:
                    writer = csv.DictWriter(file, fieldnames=autotune.CSV_FIELDS)
                    writer.writeheader()
                    writer.writerows([self.row, {**self.row, "window_end_epoch": time.time(), **change}])
                self.assertFalse(autotune.apply_best_settings_for_all()["applied"])
                apply_settings.assert_not_called()

    @mock.patch("autotune.apply_system_settings")
    def test_saved_profile_cannot_bypass_current_or_fault_guard(self, apply_settings):
        for current in (25000, 27000, None, float("nan")):
            with self.subTest(current=current):
                self.get_system_info.return_value["current"] = current
                result = autotune.apply_best_settings_for_all()
                self.assertFalse(result["applied"])
                self.assertIn("live safety check", result["skipped"][0]["reason"])
                apply_settings.assert_not_called()
        self.get_system_info.return_value.update(current=13000, hardwareFault="overcurrent")
        self.assertFalse(autotune.apply_best_settings_for_all()["applied"])
        apply_settings.assert_not_called()

    @mock.patch("autotune.apply_system_settings")
    def test_apply_best_uses_external_cooling_policy(self, apply_settings):
        current = config.load_config()
        current["miners"][0]["policy_overrides"] = {"fan_telemetry_enabled": False}
        config.save_config(current)
        self.get_system_info.return_value.pop("fanspeed")
        self.get_system_info.return_value.pop("fanrpm")
        self.assertFalse(autotune.apply_best_settings_for_all()["applied"])
        apply_settings.assert_not_called()
        self.seed_qualified_rows()
        apply_settings.return_value = (True, "applied")
        self.verified_readback()

        result = autotune.apply_best_settings_for_all()

        self.assertEqual(len(result["applied"]), 1, result)
        apply_settings.assert_called_once()

    @mock.patch("autotune.apply_system_settings")
    def test_saved_point_requires_same_firmware_and_a_bounded_step(self, apply_settings):
        live = self.get_system_info.return_value
        live.update(version="v2.15.4")
        self.assertFalse(autotune.apply_best_settings_for_all()["applied"])
        self.seed_qualified_rows()
        for frequency, voltage in ((525, 1150), (650, 1135), (645, 1145)):
            live.update(frequency=frequency, actualFrequency=frequency, coreVoltage=voltage,
                        coreVoltageActual=voltage - 7)
            result = autotune.apply_best_settings_for_all()
            self.assertIn("guarded ramp", result["skipped"][0]["reason"])
        apply_settings.assert_not_called()

    @mock.patch("autotune.apply_system_settings")
    def test_saved_point_cannot_bypass_timing_evidence(self, apply_settings):
        path = autotune._timing_margin_state_path("Test Miner", "00:00:5E:00:53:AB", self.logs_dir)
        future = time.time() + 1000
        for state in ({"active_trial": {"stage": "candidate"}}, {"derating": {"active": True}},
                      {"rejected_pairs": {"650:1150": {"cooldown_until_epoch": future}}},
                      {"episode_cooldowns": {"650:1150": {"cooldown_until_epoch": future}}},
                      {"rejected_pairs": ["bad"]},
                      {"learned_floors": {"640": {"frequency_mhz": 640, "voltage_mv": 1155,
                                                  "expires_at_epoch": future}}}):
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(state, handle)
            self.assertFalse(autotune.apply_best_settings_for_all()["applied"], state)
        apply_settings.assert_not_called()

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
            "00:00:5E:00:53:AB",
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

    @mock.patch("autotune.apply_system_settings")
    def test_apply_best_cannot_bypass_pending_reduction(self, apply_settings):
        path = autotune._timing_margin_state_path("Test Miner", "00:00:5E:00:53:AB", self.logs_dir)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"pending_rollback": {"frequency_mhz": 525, "voltage_mv": 1050}}, handle)
        result = autotune.apply_best_settings_for_all()
        self.assertIn("rollback", result["skipped"][0]["reason"])
        apply_settings.assert_not_called()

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


class HardenedMaximumResumeTests(unittest.TestCase):
    def test_only_current_criteria_maximums_park_the_optimizer(self):
        from hypertune import OPTIMIZER_CRITERIA_VERSION

        current = {"qualified_at_epoch": 1.0, "criteria_version": OPTIMIZER_CRITERIA_VERSION}
        stale = {"qualified_at_epoch": 1.0, "criteria_version": "2026-09-22.legacy"}
        unstamped = {"qualified_at_epoch": 1.0}

        self.assertTrue(autotune._hardened_maximum_resumable(current))
        self.assertFalse(autotune._hardened_maximum_resumable(stale))
        self.assertFalse(autotune._hardened_maximum_resumable(unstamped))
        self.assertFalse(autotune._hardened_maximum_resumable(None))


class ReadbackAndDiagnosticEvidenceTests(unittest.TestCase):
    @staticmethod
    def samples():
        return [
            {
                "ts": index * 5.0,
                "temp": 53.0,
                "asic_temp": 53.0,
                "vr_temp": 65.0,
                "hash_rate": 1900.0,
                "power": 33.0,
                "frequency": 950.0,
                "core_voltage": 1218.0,
                "output_current_a": 23.0,
                "input_voltage_mv": 5200.0,
                "expected_hashrate": 1938.0,
                "error_pct": 0.1,
                "domains": [475.0, 475.0, 475.0, 475.0],
            }
            for index in range(6)
        ]

    def test_complete_actual_readback_remains_valid(self):
        samples = self.samples()
        samples[-1]["frequency"] = 949.5
        samples[-1]["core_voltage"] = 1217.0
        stats = autotune._summarize_observation(samples)
        self.assertAlmostEqual(stats["avg_frequency"], 950.0 - 0.5 / 6)
        self.assertAlmostEqual(stats["avg_voltage"], 1218.0 - 1.0 / 6)
        self.assertTrue(autotune._build_tuning_observation(stats, 950, 1225).valid)

    def test_one_missing_or_invalid_actual_readback_invalidates_whole_window(self):
        for field, aggregate in (("frequency", "avg_frequency"), ("core_voltage", "avg_voltage")):
            for value in (None, float("nan"), float("inf"), -1.0, 0.0, True, "invalid"):
                with self.subTest(field=field, value=value):
                    samples = self.samples()
                    samples[2][field] = value
                    stats = autotune._summarize_observation(samples)
                    self.assertIsNone(stats[aggregate])
                    self.assertFalse(autotune._build_tuning_observation(stats, 950, 1225).valid)
                    self.assertEqual(stats["output_current_a"], 23.0)

    def test_absent_actual_field_is_not_averaged_around(self):
        for field in ("frequency", "core_voltage"):
            with self.subTest(field=field):
                samples = self.samples()
                samples[2].pop(field)
                stats = autotune._summarize_observation(samples)
                self.assertFalse(autotune._build_tuning_observation(stats, 950, 1225).valid)

    def test_invalid_current_stays_missing_with_complete_actual_readback(self):
        samples = self.samples()
        samples[2]["output_current_a"] = None
        stats = autotune._summarize_observation(samples)
        self.assertEqual(stats["avg_frequency"], 950.0)
        self.assertEqual(stats["avg_voltage"], 1218.0)
        self.assertIsNone(stats["output_current_a"])
        self.assertIsNone(stats["output_current_p95_a"])
        self.assertIsNone(stats["output_current_max_a"])

    def test_legacy_csv_selector_excludes_diagnostic_and_unknown_window_kinds(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "metrics.csv")
            fields = ["frequency_mhz", "voltage_mv", "hashrate_ghs", "window_kind"]
            with open(path, "w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()
                for frequency, kind in ((950, "qualification"), (940, ""),
                                        (960, "diagnostic"), (970, "unknown")):
                    writer.writerow({"frequency_mhz": frequency, "voltage_mv": 1225,
                                     "hashrate_ghs": frequency * 2.0, "window_kind": kind})
            candidates = autotune._load_metrics_candidates(path)
            self.assertEqual({row["freq"] for row in candidates}, {940.0, 950.0})

    def test_pre_marker_csv_remains_available_as_legacy_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "metrics.csv")
            with open(path, "w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=["frequency_mhz", "voltage_mv", "hashrate_ghs"])
                writer.writeheader()
                writer.writerow({"frequency_mhz": 950, "voltage_mv": 1225, "hashrate_ghs": 1900})
            self.assertEqual(len(autotune._load_metrics_candidates(path)), 1)
