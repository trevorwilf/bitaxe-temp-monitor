import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import autotune
from recovery import (
    CrashSignal,
    RecoveryPolicy,
    RecoveryTracker,
    append_recovery_event,
    evaluate_recovery_health,
    recovery_paths,
    safe_telemetry_snapshot,
)


def healthy_info(**updates):
    info = {
        "frequency": 525,
        "actualFrequency": 525,
        "coreVoltage": 1150,
        "coreVoltageActual": 1142,
        "hashRate": 1100,
        "hashRate_1m": 1080,
        "expectedHashrate": 1070,
        "power": 20.0,
        "voltage": 5289,
        "temp": 53,
        "vrTemp": 58,
        "fanspeed": 40,
        "fanrpm": 4700,
        "miningPaused": False,
        "uptimeSeconds": 1000,
    }
    info.update(updates)
    return info


class RecoveryDetectionTests(unittest.TestCase):
    def make_tracker(self, **policy_updates):
        policy = RecoveryPolicy(**policy_updates)
        return RecoveryTracker(policy, 1000, 525, 1150)

    def test_absent_fault_fields_are_healthy(self):
        tracker = self.make_tracker()
        self.assertIsNone(
            tracker.inspect(
                healthy_info(),
                expected_hashrate=1070,
                configured_voltage=1150,
                detection_allowed=True,
                now=100,
            )
        )

    def test_explicit_power_and_hardware_faults_are_immediate(self):
        tracker = self.make_tracker()
        signal = tracker.inspect(
            healthy_info(power_fault="TPS546 overcurrent"),
            1070,
            1150,
            True,
            now=100,
        )
        self.assertEqual(signal.reason, "power_fault")

        signal = tracker.inspect(
            healthy_info(hardware_fault="ASIC init failed"),
            1070,
            1150,
            True,
            now=101,
        )
        self.assertEqual(signal.reason, "hardware_fault")

    def test_regulator_off_signature_is_immediate(self):
        tracker = self.make_tracker()
        signal = tracker.inspect(
            healthy_info(hashRate=0, coreVoltageActual=0, power=3),
            1070,
            1150,
            True,
            now=100,
        )
        self.assertEqual(signal.reason, "regulator_off")

    def test_zero_hash_must_persist_and_timer_resets(self):
        tracker = self.make_tracker(zero_hash_seconds=30)
        zero = healthy_info(hashRate=0, hashRate_1m=0)
        self.assertIsNone(tracker.inspect(zero, 1070, 1150, True, now=100))
        self.assertIsNone(tracker.inspect(zero, 1070, 1150, True, now=129))
        self.assertIsNone(
            tracker.inspect(healthy_info(), 1070, 1150, True, now=130)
        )
        self.assertIsNone(tracker.inspect(zero, 1070, 1150, True, now=131))
        signal = tracker.inspect(zero, 1070, 1150, True, now=161)
        self.assertEqual(signal.reason, "zero_hash")

    def test_zero_hash_with_low_input_voltage_is_classified(self):
        tracker = self.make_tracker(zero_hash_seconds=5)
        zero = healthy_info(hashRate=0, hashRate_1m=0, voltage=4.6)
        self.assertIsNone(tracker.inspect(zero, 1070, 1150, True, now=100))
        signal = tracker.inspect(zero, 1070, 1150, True, now=105)
        self.assertEqual(signal.reason, "input_undervoltage")
        self.assertEqual(signal.details["input_voltage_mv"], 4600)

    def test_fan_stall_and_manual_pause_do_not_recommend_restart(self):
        tracker = self.make_tracker(zero_hash_seconds=5)
        paused = tracker.inspect(
            healthy_info(miningPaused=True), 1070, 1150, True, now=100
        )
        self.assertTrue(paused.manual_hold)
        self.assertFalse(paused.restart_recommended)

        stalled = healthy_info(fanrpm=0, fanspeed=60, temp=55)
        self.assertIsNone(tracker.inspect(stalled, 1070, 1150, True, now=101))
        signal = tracker.inspect(stalled, 1070, 1150, True, now=106)
        self.assertEqual(signal.reason, "fan_stall")
        self.assertTrue(signal.manual_hold)

    def test_api_reconnect_detects_uptime_reset(self):
        tracker = self.make_tracker(api_failure_threshold=3)
        tracker.note_api_success(healthy_info(uptimeSeconds=1000), now=100)
        self.assertFalse(tracker.note_api_failure(now=101))
        self.assertFalse(tracker.note_api_failure(now=102))
        self.assertTrue(tracker.note_api_failure(now=103))
        status = tracker.note_api_success(
            healthy_info(uptimeSeconds=15), now=110
        )
        self.assertTrue(status.had_outage)
        self.assertTrue(status.rebooted)
        self.assertEqual(status.previous_failures, 3)


class RecoveryVerificationTests(unittest.TestCase):
    def setUp(self):
        self.policy = RecoveryPolicy(min_hashrate_ratio=0.5)

    def check(self, info):
        return evaluate_recovery_health(info, 1070, 525, 1150, self.policy)

    def test_healthy_gamma_telemetry_passes(self):
        healthy, reasons = self.check(healthy_info())
        self.assertTrue(healthy)
        self.assertEqual(reasons, [])

    def test_verification_rejects_each_critical_failure(self):
        cases = {
            "fault": healthy_info(power_fault="overcurrent"),
            "low core": healthy_info(coreVoltageActual=100),
            "low clock": healthy_info(actualFrequency=100),
            "low input": healthy_info(voltage=4600),
            "fan": healthy_info(fanrpm=0),
            "hash": healthy_info(hashRate=0, hashRate_1m=0),
            "pause": healthy_info(miningPaused=True),
            "missing core": {
                key: value
                for key, value in healthy_info().items()
                if key != "coreVoltageActual"
            },
            "missing input": {
                key: value
                for key, value in healthy_info().items()
                if key != "voltage"
            },
            "missing fan": {
                key: value
                for key, value in healthy_info().items()
                if key != "fanrpm"
            },
        }
        for name, info in cases.items():
            with self.subTest(name=name):
                healthy, reasons = self.check(info)
                self.assertFalse(healthy)
                self.assertTrue(reasons)

    @mock.patch("autotune.get_system_info")
    def test_post_restart_health_soak_resets_after_api_gap(self, get_info):
        class ClockEvent:
            def __init__(self):
                self.now = 0.0

            def is_set(self):
                return False

            def wait(self, seconds):
                self.now += seconds
                return False

        clock = ClockEvent()
        get_info.side_effect = [
            healthy_info(),
            "temporary API error",
            healthy_info(),
            healthy_info(),
            healthy_info(),
        ]
        policy = RecoveryPolicy(
            verify_seconds=10,
            boot_timeout_seconds=30,
            poll_seconds=5,
        )
        with mock.patch("autotune.time.monotonic", side_effect=lambda: clock.now):
            recovered, _, reasons = autotune._wait_for_hashrate_recovery(
                "192.168.1.10",
                stop_event=clock,
                expected_hashrate_ghs=1070,
                recovery_frequency=525,
                recovery_voltage=1150,
                policy=policy,
            )

        self.assertTrue(recovered)
        self.assertEqual(reasons, [])
        self.assertEqual(get_info.call_count, 5)


class RecoveryStateTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_path, self.event_path = recovery_paths(
            self.temp_dir.name, "Gamma", "AA:BB:CC:DD:EE:FF"
        )
        self.now = time.time()
        self.policy = RecoveryPolicy(
            cooldown_seconds=60,
            max_restarts=2,
            restart_window_seconds=300,
            max_crashes=2,
            derate_step_mhz=50,
            quarantine_seconds=600,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def tracker(self):
        return RecoveryTracker(
            self.policy,
            configured_max_frequency=1000,
            safe_frequency=525,
            safe_voltage=1150,
            state_path=self.state_path,
            event_path=self.event_path,
            now=self.now,
        )

    def test_crash_derates_caps_cools_and_persists_quarantine(self):
        tracker = self.tracker()
        tracker.record_crash(
            CrashSignal("zero_hash", "stopped"),
            failed_frequency=900,
            failed_voltage=1250,
            telemetry=healthy_info(hashRate=0),
            now=self.now,
        )
        self.assertEqual(tracker.runtime_max_frequency, 850)
        self.assertFalse(tracker.can_optimize(self.now + 59))
        self.assertTrue(tracker.can_optimize(self.now + 61))
        self.assertEqual(tracker.failed_profiles[0]["profile"], "900MHz/1250mV")

        restored = self.tracker()
        self.assertEqual(restored.runtime_max_frequency, 850)
        self.assertEqual(restored.crash_count, 1)
        self.assertEqual(len(restored.failed_profiles), 1)

        with open(self.event_path, "r", encoding="utf-8") as handle:
            event = json.loads(handle.readline())
        self.assertEqual(event["event"], "crash_detected")
        self.assertNotIn("macAddr", event["telemetry"])

    def test_expired_quarantine_lifts_runtime_cap_without_process_restart(self):
        tracker = self.tracker()
        tracker.record_crash(
            CrashSignal("zero_hash", "stopped"),
            failed_frequency=900,
            failed_voltage=1250,
            telemetry=healthy_info(hashRate=0),
            now=self.now,
        )
        self.assertEqual(tracker.runtime_max_frequency, 850)

        changed = tracker.refresh(self.now + self.policy.quarantine_seconds + 1)

        self.assertTrue(changed)
        self.assertEqual(tracker.runtime_max_frequency, 1000)
        self.assertEqual(tracker.crash_count, 0)
        self.assertEqual(tracker.failed_profiles, [])

    def test_restart_budget_is_sliding_window(self):
        tracker = self.tracker()
        tracker.record_restart(self.now)
        tracker.record_restart(self.now + 1)
        self.assertFalse(tracker.restart_allowed(self.now + 2))
        self.assertTrue(tracker.restart_allowed(self.now + 301))

    def test_safe_hold_survives_process_restart(self):
        tracker = self.tracker()
        tracker.mark_failed("manual review required", healthy_info(), now=self.now)
        restored = self.tracker()
        self.assertTrue(restored.hold)
        self.assertIn("manual review", restored.hold_reason)

        # Safe hold is an explicit lockout, not an ordinary quarantine expiry.
        much_later = RecoveryTracker(
            self.policy,
            configured_max_frequency=1000,
            safe_frequency=525,
            safe_voltage=1150,
            state_path=self.state_path,
            event_path=self.event_path,
            now=self.now + self.policy.quarantine_seconds + 1,
        )
        self.assertTrue(much_later.hold)

    def test_explicit_clear_resets_hold_cap_and_budgets(self):
        tracker = self.tracker()
        tracker.record_crash(
            CrashSignal("zero_hash", "stopped"),
            900,
            1250,
            healthy_info(hashRate=0),
            now=self.now,
        )
        tracker.record_restart(self.now)
        tracker.mark_failed("manual review required", healthy_info(), now=self.now)

        tracker.clear(now=self.now + 1)

        self.assertFalse(tracker.hold)
        self.assertEqual(tracker.crash_count, 0)
        self.assertEqual(tracker.runtime_max_frequency, 1000)
        self.assertEqual(tracker.failed_profiles, [])
        self.assertTrue(tracker.restart_allowed(self.now + 1))

    def test_crash_budget_holds_after_verified_recovery(self):
        tracker = self.tracker()
        for offset in (0, 10):
            tracker.record_crash(
                CrashSignal("zero_hash", "stopped"),
                900 - offset,
                1250,
                healthy_info(hashRate=0),
                now=self.now + offset,
            )
            tracker.mark_success(healthy_info(), now=self.now + offset)
        self.assertTrue(tracker.hold)
        self.assertIn("Crash budget exhausted", tracker.hold_reason)

    def test_safe_snapshot_excludes_identity_and_pool_secrets(self):
        snapshot = safe_telemetry_snapshot(
            healthy_info(
                macAddr="AA:BB:CC:DD:EE:FF",
                ssid="private-wifi",
                stratumURL="pool.example",
                stratumPassword="secret",
            )
        )
        for key in ("macAddr", "ssid", "stratumURL", "stratumPassword"):
            self.assertNotIn(key, snapshot)

    def test_nonfinite_diagnostic_value_is_sanitized(self):
        path = os.path.join(self.temp_dir.name, "events.jsonl")
        self.assertTrue(append_recovery_event(path, {"power": float("nan")}))
        with open(path, "r", encoding="utf-8") as handle:
            event = json.loads(handle.readline())
        self.assertIsNone(event["power"])

    def test_unwritable_diagnostics_do_not_block_in_memory_derating(self):
        blocking_file = os.path.join(self.temp_dir.name, "not-a-directory")
        with open(blocking_file, "w", encoding="utf-8") as handle:
            handle.write("block directory creation")
        tracker = RecoveryTracker(
            self.policy,
            configured_max_frequency=1000,
            safe_frequency=525,
            safe_voltage=1150,
            state_path=os.path.join(blocking_file, "state.json"),
            event_path=os.path.join(blocking_file, "events.jsonl"),
            now=self.now,
        )

        tracker.record_crash(
            CrashSignal("zero_hash", "stopped"),
            900,
            1250,
            healthy_info(hashRate=0),
            now=self.now,
        )

        self.assertEqual(tracker.runtime_max_frequency, 850)
        self.assertEqual(tracker.crash_count, 1)
        self.assertFalse(tracker.clear(now=self.now + 1))


class RecoveryOrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        state_path, event_path = recovery_paths(self.temp_dir.name, "Gamma")
        self.tracker = RecoveryTracker(
            RecoveryPolicy(
                verify_seconds=10,
                boot_timeout_seconds=30,
                cooldown_seconds=60,
                max_restarts=2,
            ),
            configured_max_frequency=1000,
            safe_frequency=525,
            safe_voltage=1150,
            state_path=state_path,
            event_path=event_path,
        )
        self.logs = []

    def tearDown(self):
        self.temp_dir.cleanup()
        with autotune._planned_restart_lock:
            autotune._planned_restart_deadlines.clear()

    @mock.patch("autotune._wait_for_hashrate_recovery")
    @mock.patch("autotune.restart_bitaxe")
    @mock.patch("autotune.apply_system_settings")
    def test_recovery_applies_safe_pair_before_restart_and_verifies(
        self, apply_settings, restart, wait_for_recovery
    ):
        apply_settings.return_value = (True, "safe applied")
        restart.return_value = "192.168.1.10 -> Restart initiated."
        wait_for_recovery.return_value = (True, healthy_info(), [])

        recovered, _, _ = autotune._perform_crash_recovery(
            "192.168.1.10",
            self.tracker,
            CrashSignal("zero_hash", "stopped"),
            healthy_info(hashRate=0),
            900,
            1250,
            1070,
            lambda message, level: self.logs.append((message, level)),
            threading.Event(),
        )

        self.assertTrue(recovered)
        apply_settings.assert_called_once_with("192.168.1.10", 1150, 525)
        restart.assert_called_once_with("192.168.1.10", planned=False)
        wait_for_recovery.assert_called_once()
        self.assertEqual(self.tracker.crash_count, 1)
        self.assertFalse(self.tracker.can_optimize())

    @mock.patch("autotune.restart_bitaxe")
    @mock.patch("autotune.apply_system_settings")
    def test_manual_hold_derates_without_restart(self, apply_settings, restart):
        apply_settings.return_value = (True, "safe applied")
        recovered, _, _ = autotune._perform_crash_recovery(
            "192.168.1.10",
            self.tracker,
            CrashSignal(
                "fan_stall",
                "fan stopped",
                restart_recommended=False,
                manual_hold=True,
            ),
            healthy_info(fanrpm=0),
            900,
            1250,
            1070,
            lambda message, level: self.logs.append((message, level)),
            threading.Event(),
        )
        self.assertFalse(recovered)
        self.assertTrue(self.tracker.hold)
        restart.assert_not_called()

    @mock.patch("autotune.restart_bitaxe")
    @mock.patch("autotune.apply_system_settings")
    def test_operator_stop_does_not_create_persistent_failure_hold(
        self, apply_settings, restart
    ):
        stop_event = threading.Event()
        stop_event.set()
        recovered, _, reason = autotune._perform_crash_recovery(
            "192.168.1.10",
            self.tracker,
            CrashSignal("zero_hash", "stopped"),
            healthy_info(hashRate=0),
            900,
            1250,
            1070,
            lambda message, level: self.logs.append((message, level)),
            stop_event,
        )
        self.assertFalse(recovered)
        self.assertIn("stop request", reason)
        self.assertFalse(self.tracker.hold)
        apply_settings.assert_not_called()
        restart.assert_not_called()

    @mock.patch("autotune.requests.post")
    def test_operator_restart_is_registered_as_planned(self, post):
        response = mock.Mock(is_redirect=False)
        post.return_value = response

        message = autotune.restart_bitaxe("192.168.1.10")

        self.assertIn("Restart initiated", message)
        self.assertTrue(autotune._consume_planned_restart("192.168.1.10"))
        self.assertFalse(autotune._consume_planned_restart("192.168.1.10"))

    @mock.patch("autotune.apply_system_settings")
    @mock.patch("autotune.get_asic_info", return_value="API unavailable")
    def test_tuner_fails_closed_without_any_safe_profile(
        self, _get_asic, apply_settings
    ):
        runtime_config = {
            "miners": [],
            "enforce_safe_pairing": False,
            "crash_recovery_enabled": True,
        }
        with mock.patch("autotune.load_config", return_value=runtime_config):
            autotune.monitor_and_adjust(
                "192.168.1.10",
                "Gamma",
                5,
                lambda _message, _level: None,
                500,
                700,
                1000,
                1250,
                70,
                50,
                625,
                1150,
                90,
                "AA:BB:CC:DD:EE:FF",
                "Gamma",
                threading.Event(),
            )
        apply_settings.assert_not_called()

    @mock.patch("autotune.get_system_info")
    @mock.patch("autotune.get_asic_info")
    @mock.patch("autotune.apply_system_settings")
    def test_zero_hash_never_enters_the_upward_tuning_path(
        self, apply_settings, get_asic, get_info
    ):
        class StopAfterWaits:
            def __init__(self, limit):
                self.limit = limit
                self.count = 0
                self.stopped = False

            def is_set(self):
                return self.stopped

            def set(self):
                self.stopped = True

            def wait(self, _seconds):
                self.count += 1
                if self.count >= self.limit:
                    self.stopped = True
                return self.stopped

        miner = {
            "nickname": "Gamma",
            "type": "Gamma",
            "ip": "192.168.1.10",
            "mac": "AA:BB:CC:DD:EE:FF",
            "min_freq": 500,
            "max_freq": 700,
            "start_freq": 625,
            "min_volt": 1000,
            "max_volt": 1250,
            "start_volt": 1150,
            "max_temp": 70,
            "max_watts": 50,
            "max_vr_temp": 90,
            "max_error_pct": 1.25,
            "target_hashrate": 1400,
            "recovery_freq": "",
            "recovery_volt": "",
            "enabled": True,
        }
        runtime_config = {
            "miners": [miner],
            "logs_dir": self.temp_dir.name,
            "enforce_safe_pairing": False,
            "flatline_detection_enabled": True,
            "flatline_hashrate_repeat_count": 2,
            "crash_recovery_enabled": True,
            "recovery_zero_hash_seconds": 30,
            "recovery_api_failure_threshold": 3,
            "recovery_verify_seconds": 10,
            "recovery_boot_timeout_seconds": 30,
            "recovery_cooldown_seconds": 60,
            "recovery_max_restarts": 2,
            "recovery_restart_window_seconds": 3600,
            "recovery_max_crashes": 3,
            "recovery_derate_step_mhz": 50,
            "recovery_quarantine_seconds": 600,
            "recovery_poll_seconds": 1,
            "recovery_min_input_voltage_mv": 4750,
            "recovery_min_hashrate_ratio": 0.5,
            "voltage_step": 10,
            "frequency_step": 25,
            "temp_tolerance": 2,
            "refresh_interval": 5,
            "autotune_settle_time": 0,
            "hashrate_drop_threshold_pct": 1,
            "hashrate_drop_consecutive_sample_sets": 2,
        }
        zero_info = healthy_info(
            frequency=625,
            actualFrequency=625,
            hashRate=0,
            hashRate_1m=0,
            expectedHashrate=1275,
        )
        get_asic.return_value = {
            "defaultFrequency": 525,
            "defaultVoltage": 1150,
        }
        get_info.return_value = zero_info
        apply_settings.return_value = (True, "applied")
        clock = [0]

        def fake_time():
            clock[0] += 10
            return clock[0]

        stop_event = StopAfterWaits(7)
        with (
            mock.patch("autotune.load_config", return_value=runtime_config),
            mock.patch("autotune.time.time", side_effect=fake_time),
        ):
            autotune.monitor_and_adjust(
                miner["ip"],
                miner["type"],
                5,
                lambda _message, _level: None,
                miner["min_freq"],
                miner["max_freq"],
                miner["min_volt"],
                miner["max_volt"],
                miner["max_temp"],
                miner["max_watts"],
                miner["start_freq"],
                miner["start_volt"],
                miner["max_vr_temp"],
                miner["mac"],
                miner["nickname"],
                stop_event,
            )

        # The only write is the ordinary initial profile. Zero hash never causes
        # a frequency/voltage increase while the crash timer is still maturing.
        apply_settings.assert_called_once_with("192.168.1.10", 1150, 525)


if __name__ == "__main__":
    unittest.main()
