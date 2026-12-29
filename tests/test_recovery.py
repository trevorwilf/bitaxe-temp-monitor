import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import autotune
from capabilities import OutputCurrentPolicy
from hypertune import OperatingPoint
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
        "macAddr": "AA:BB:CC:DD:EE:FF",
        "ASICModel": "BM1370",
        "boardVersion": "601",
        "version": "v2.14.2",
        "frequency": 525,
        "actualFrequency": 525,
        "coreVoltage": 1150,
        "coreVoltageActual": 1142,
        "hashRate": 1100,
        "hashRate_1m": 1080,
        "expectedHashrate": 1070,
        "errorPercentage": 0.1,
        "power": 20.0,
        "current": 13000,
        "voltage": 5289,
        "temp": 53,
        "vrTemp": 58,
        "fanspeed": 40,
        "fanrpm": 4700,
        "miningPaused": False,
        "uptimeSeconds": 1000,
        "sharesAccepted": 10,
        "sharesRejected": 0,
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

    def test_hard_current_is_immediate_even_during_settling_or_recovery_disabled(self):
        for enabled in (True, False):
            tracker = self.make_tracker(enabled=enabled)
            signal = tracker.inspect(healthy_info(current=27000), 1070, 1150, False, now=100)
            self.assertEqual(signal.reason, "output_overcurrent")
            self.assertTrue(signal.manual_hold)

    def test_explicit_lower_current_guard_is_retained_across_sparse_polls(self):
        tracker = RecoveryTracker(RecoveryPolicy(), 1000, 525, 1150,
                                  output_current_policy=OutputCurrentPolicy(20, 22))
        signal = tracker.inspect(healthy_info(current=22000), 1070, 1150, False, now=100)
        self.assertEqual(signal.reason, "output_overcurrent")
        signal = tracker.inspect({"current": 22000}, 1070, 1150, False, now=101)
        self.assertEqual(signal.reason, "output_overcurrent")

    def test_current_pressure_or_missing_telemetry_blocks_optimization_not_recovery_derate(self):
        tracker = self.make_tracker()
        for current in (25000, None, float("nan"), -322):
            self.assertIsNone(tracker.inspect(healthy_info(current=current), 1070, 1150, True, now=100))
            self.assertFalse(tracker.can_optimize(now=100))
            upward = tracker.authorize_candidate(905, 1225, current_frequency_mhz=900,
                                                  current_voltage_mv=1200, now=100)
            self.assertFalse(upward.allowed)
            safe = tracker.authorize_candidate(525, 1150, current_frequency_mhz=900,
                                               current_voltage_mv=1200, now=100)
            self.assertTrue(safe.allowed)

    def test_current_and_fault_aliases_do_not_apply_gamma_units_to_unknown_board(self):
        tracker = self.make_tracker()
        self.assertIsNone(tracker.inspect(healthy_info(boardVersion="999", current=50000),
                                         1070, 1150, True, now=100))
        signal = tracker.inspect(healthy_info(powerFault="IOUT Overcurrent Fault"),
                                 1070, 1150, False, now=101)
        self.assertEqual(signal.reason, "output_overcurrent")

    def test_electrical_containment_prohibits_combined_frequency_drop_and_voltage_rise(self):
        tracker = self.make_tracker()
        tracker.record_crash(CrashSignal("output_overcurrent", "27 A guard"),
                             950, 1225, healthy_info(), now=100)
        result = tracker.authorize_candidate(900, 1230, current_frequency_mhz=950,
                                             current_voltage_mv=1225, now=101)
        self.assertFalse(result.allowed)
        self.assertIn("containment", result.reason)
        self.assertEqual(tracker.effective_safe_point(now=101), (525, 1150))

    def test_repeated_latched_fault_is_one_incident_with_one_clearing_restart(self):
        tracker = self.make_tracker()
        signal = tracker.inspect(
            healthy_info(power_fault="Power Fault Detected."),
            expected_hashrate=1070,
            configured_voltage=1300,
            detection_allowed=True,
            now=100,
        )
        self.assertEqual(signal.reason, "power_fault")
        # Before any hold exists the signal is a fresh crash.
        self.assertEqual(tracker.classify_repeat_fault(signal, 1070, 1300, now=100), "new")

        tracker.record_crash(signal, 1070, 1300, healthy_info(), now=100)
        tracker.mark_manual_hold(signal.message, healthy_info(), now=100)
        safe_frequency, safe_voltage = tracker.effective_safe_point()

        # Still reported at the safe point: latched, one restart is warranted.
        self.assertEqual(
            tracker.classify_repeat_fault(signal, safe_frequency, safe_voltage, now=107),
            "latched",
        )
        tracker.note_latched_fault_restart(now=107)
        self.assertEqual(
            tracker.classify_repeat_fault(signal, safe_frequency, safe_voltage, now=114),
            "held",
        )
        self.assertEqual(tracker.crash_count, 1)

        # A different point or a different fault is a new incident.
        self.assertEqual(
            tracker.classify_repeat_fault(signal, safe_frequency + 25, safe_voltage, now=120),
            "new",
        )
        other = CrashSignal("hardware_fault", "Firmware reported a hardware fault: x", manual_hold=True)
        self.assertEqual(
            tracker.classify_repeat_fault(other, safe_frequency, safe_voltage, now=120),
            "new",
        )

        # Verified recovery re-arms the single clearing restart.
        tracker.mark_success(healthy_info(), now=200)
        self.assertIsNone(tracker.latched_fault_restart_at)

    def test_explicit_power_and_hardware_faults_are_immediate(self):
        tracker = self.make_tracker()
        signal = tracker.inspect(
            healthy_info(power_fault="TPS546 overcurrent"),
            1070,
            1150,
            True,
            now=100,
        )
        self.assertEqual(signal.reason, "output_overcurrent")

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

    def test_transient_zero_hash_emits_started_and_cleared_lifecycle(self):
        tracker = self.make_tracker(zero_hash_seconds=30)
        zero = healthy_info(hashRate=0, sharesAccepted=10)

        self.assertIsNone(tracker.inspect(zero, 1070, 1150, True, now=100))
        started = tracker.consume_zero_hash_transitions()
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["transition"], "started")
        self.assertEqual(started[0]["baseline_accepted_shares"], 10)
        self.assertEqual(started[0]["starts_last_hour"], 1)

        self.assertIsNone(
            tracker.inspect(healthy_info(hashRate=1100), 1070, 1150, True, now=105)
        )
        cleared = tracker.consume_zero_hash_transitions()
        self.assertEqual(len(cleared), 1)
        self.assertEqual(cleared[0]["transition"], "cleared")
        self.assertEqual(cleared[0]["reason"], "instantaneous_hash_recovered")
        self.assertEqual(cleared[0]["duration_seconds"], 5)

    def test_accepted_share_progress_corroborates_liveness_during_raw_zero(self):
        tracker = self.make_tracker(zero_hash_seconds=30)
        first = healthy_info(hashRate=0, hashRate_1m=1080, sharesAccepted=10)
        progressed = healthy_info(hashRate=0, hashRate_1m=1080, sharesAccepted=11)

        self.assertIsNone(tracker.inspect(first, 1070, 1150, True, now=100))
        tracker.consume_zero_hash_transitions()
        self.assertIsNone(tracker.inspect(progressed, 1070, 1150, True, now=131))

        self.assertIsNone(tracker.zero_hash_since)
        transitions = tracker.consume_zero_hash_transitions()
        self.assertEqual(len(transitions), 1)
        self.assertEqual(transitions[0]["transition"], "cleared")
        self.assertEqual(transitions[0]["reason"], "accepted_share_progress")
        self.assertEqual(transitions[0]["accepted_share_delta"], 1)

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

    def test_reject_storm_with_frozen_accepts_signals_share_stall(self):
        tracker = self.make_tracker(share_reject_storm_count=12)
        self.assertIsNone(
            tracker.inspect(
                healthy_info(sharesAccepted=834, sharesRejected=0),
                1070, 1150, True, now=100,
            )
        )
        self.assertIsNone(
            tracker.inspect(
                healthy_info(sharesAccepted=834, sharesRejected=11),
                1070, 1150, True, now=400,
            )
        )
        signal = tracker.inspect(
            healthy_info(sharesAccepted=834, sharesRejected=12),
            1070, 1150, True, now=700,
        )
        self.assertEqual(signal.reason, "share_stall")
        self.assertTrue(signal.restart_recommended)
        self.assertFalse(signal.manual_hold)
        self.assertEqual(signal.details["rejected_since_last_accept"], 12)

    def test_accepted_progress_rebaselines_the_share_watch(self):
        tracker = self.make_tracker(share_reject_storm_count=5)
        self.assertIsNone(
            tracker.inspect(
                healthy_info(sharesAccepted=10, sharesRejected=0),
                1070, 1150, True, now=100,
            )
        )
        self.assertIsNone(
            tracker.inspect(
                healthy_info(sharesAccepted=10, sharesRejected=4),
                1070, 1150, True, now=400,
            )
        )
        # One accepted share re-baselines both counters; earlier rejects no
        # longer count toward the storm threshold.
        self.assertIsNone(
            tracker.inspect(
                healthy_info(sharesAccepted=11, sharesRejected=8),
                1070, 1150, True, now=700,
            )
        )
        self.assertIsNone(
            tracker.inspect(
                healthy_info(sharesAccepted=11, sharesRejected=10),
                1070, 1150, True, now=1000,
            )
        )

    def test_silent_share_stall_uses_configured_threshold(self):
        tracker = self.make_tracker(share_stall_seconds=1800)
        flat = healthy_info(sharesAccepted=100, sharesRejected=0)
        self.assertIsNone(tracker.inspect(flat, 1070, 1150, True, now=1000))
        self.assertIsNone(tracker.inspect(flat, 1070, 1150, True, now=2799))
        signal = tracker.inspect(flat, 1070, 1150, True, now=2801)
        self.assertEqual(signal.reason, "share_stall")
        self.assertTrue(signal.restart_recommended)

    def test_share_stall_threshold_scales_with_pool_difficulty(self):
        # At 1100 GH/s a 262144 pool difficulty means ~1024s per expected
        # share, so twenty intervals (~20.5k s) override the 1800s floor.
        tracker = self.make_tracker(share_stall_seconds=1800)
        flat = healthy_info(
            sharesAccepted=100, sharesRejected=0, poolDifficulty=262144
        )
        self.assertIsNone(tracker.inspect(flat, 1070, 1150, True, now=1000))
        self.assertIsNone(tracker.inspect(flat, 1070, 1150, True, now=4600))
        signal = tracker.inspect(flat, 1070, 1150, True, now=1000 + 25000)
        self.assertEqual(signal.reason, "share_stall")

    def test_share_counter_reset_after_reboot_rebaselines(self):
        tracker = self.make_tracker(share_stall_seconds=1800)
        self.assertIsNone(
            tracker.inspect(
                healthy_info(sharesAccepted=5000), 1070, 1150, True, now=1000
            )
        )
        # Firmware counters reset on reboot; a lower value must re-baseline
        # instead of counting as continued stall against the old baseline.
        self.assertIsNone(
            tracker.inspect(
                healthy_info(sharesAccepted=3), 1070, 1150, True, now=4000
            )
        )
        self.assertIsNone(
            tracker.inspect(
                healthy_info(sharesAccepted=3), 1070, 1150, True, now=4100
            )
        )

    def test_detection_suspension_clears_the_share_watch(self):
        tracker = self.make_tracker(share_stall_seconds=1800)
        flat = healthy_info(sharesAccepted=100)
        self.assertIsNone(tracker.inspect(flat, 1070, 1150, True, now=1000))
        self.assertIsNone(tracker.inspect(flat, 1070, 1150, False, now=4000))
        # The watch restarted from scratch, so a full stall period is needed.
        self.assertIsNone(tracker.inspect(flat, 1070, 1150, True, now=4001))
        signal = tracker.inspect(flat, 1070, 1150, True, now=4001 + 1801)
        self.assertEqual(signal.reason, "share_stall")

    def test_disabled_share_watch_never_signals(self):
        tracker = self.make_tracker(share_stall_enabled=False)
        flat = healthy_info(sharesAccepted=100, sharesRejected=5000)
        self.assertIsNone(tracker.inspect(flat, 1070, 1150, True, now=1000))
        self.assertIsNone(tracker.inspect(flat, 1070, 1150, True, now=999999))

    def test_policy_from_config_reads_share_stall_settings(self):
        policy = RecoveryPolicy.from_config(
            {
                "recovery_share_stall_enabled": False,
                "recovery_share_stall_seconds": 600,
                "recovery_share_reject_storm_count": 5,
            }
        )
        self.assertFalse(policy.share_stall_enabled)
        self.assertEqual(policy.share_stall_seconds, 600)
        self.assertEqual(policy.share_reject_storm_count, 5)
        clamped = RecoveryPolicy.from_config(
            {
                "recovery_share_stall_seconds": 1,
                "recovery_share_reject_storm_count": 0,
            }
        )
        self.assertEqual(clamped.share_stall_seconds, 120)
        self.assertEqual(clamped.share_reject_storm_count, 12)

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

    def test_router_only_outage_does_not_become_a_miner_reboot(self):
        tracker = self.make_tracker(api_failure_threshold=3)
        tracker.note_api_success(healthy_info(uptimeSeconds=1000), now=100)
        tracker.note_api_failure(now=101)
        tracker.note_api_failure(now=102)
        tracker.note_api_failure(now=103)

        status = tracker.note_api_success(
            healthy_info(uptimeSeconds=1130), now=230
        )

        self.assertTrue(status.had_outage)
        self.assertFalse(status.rebooted)
        self.assertEqual(status.previous_failures, 3)
        self.assertEqual(tracker.crash_count, 0)


class RecoveryVerificationTests(unittest.TestCase):
    def setUp(self):
        self.policy = RecoveryPolicy(min_hashrate_ratio=0.5)

    def check(self, info):
        return evaluate_recovery_health(info, 1070, 525, 1150, self.policy)

    def test_healthy_gamma_telemetry_passes(self):
        healthy, reasons = self.check(healthy_info())
        self.assertTrue(healthy)
        self.assertEqual(reasons, [])

    def test_602_boot_clock_cannot_inflate_recovery_verification(self):
        boot = healthy_info(boardVersion="602", version="v2.15.4", uptimeSeconds=0,
                            frequency=900, actualFrequency=50, expectedHashrate=1836,
                            smallCoreCount=2040)
        # The worker may already be enforcing 525 when AxeOS still reports 900.
        for clock in (525, 900):
            expected, rate = autotune._hashrate_basis(boot, clock)
            self.assertEqual(expected, 1836)
            self.assertEqual(rate * 900, 1836)
            recovery = rate * 525
            self.assertEqual(recovery, 1071)
            self.assertEqual(recovery * self.policy.min_hashrate_ratio, 535.5)
            self.assertFalse(evaluate_recovery_health(boot, recovery, 525, 1150, self.policy)[0])
            settled = healthy_info(boardVersion="602", expectedHashrate=1071, hashRate=535.5)
            self.assertTrue(evaluate_recovery_health(settled, recovery, 525, 1150, self.policy)[0])
            for changes in (dict(hashRate=535.49), dict(actualFrequency=50), dict(voltage=4600),
                            dict(coreVoltageActual=500), dict(miningPaused=True),
                            dict(hashrateMonitor={"asics": [{"domains": [250, 0, 250, 250]}]})):
                with self.subTest(changes=changes):
                    sample = dict(settled, **changes)
                    self.assertFalse(evaluate_recovery_health(sample, recovery, 525, 1150, self.policy)[0])

    def test_core_based_reference_remains_paired_with_its_own_clock(self):
        sample = healthy_info(boardVersion="801", frequency=900, actualFrequency=50, smallCoreCount=2040,
                              asicCount=2, expectedHashrate=1836)
        target, rate = autotune._hashrate_basis(sample, 525)
        self.assertEqual(target, 2142)
        self.assertEqual(rate * 900, 3672)
        self.assertEqual(autotune._hashrate_basis(dict(sample, actualFrequency=899.5), 525),
                         (target, rate))

    def test_602_geometry_handles_stale_firmware_rate_in_both_directions(self):
        for clock, expected in ((900, 1071), (525, 1836)):
            sample = healthy_info(boardVersion="602", frequency=clock, actualFrequency=50,
                                  expectedHashrate=expected, smallCoreCount=2040)
            self.assertEqual(autotune._hashrate_basis(sample, 525), (expected, 2.04))
        # With neither count, an old low expected rate cannot weaken the threshold.
        sample = healthy_info(boardVersion="602", frequency=900, actualFrequency=50, expectedHashrate=1071)
        self.assertEqual(autotune._hashrate_basis(sample, 525), (1071, 2.04))

    def test_other_board_uses_reported_rate_and_its_requested_clock(self):
        sample = healthy_info(ASICModel="BM1368", boardVersion="401", frequency=600,
                              expectedHashrate=900, actualFrequency=50)
        self.assertEqual(autotune._hashrate_basis(sample, 525), (900, 1.5))

    def test_missing_or_unusable_reference_never_uses_starting_pll(self):
        for raw in (0, None, float("nan"), True, -20):
            sample = healthy_info(frequency=raw, actualFrequency=50, expectedHashrate=1836)
            self.assertEqual(autotune._hashrate_basis(sample, 525), (1836, 2.04))
            self.assertEqual(autotune._hashrate_basis(dict(sample, expectedHashrate=raw), 525),
                             (0, 2.04))

    def test_stale_moving_averages_never_qualify_recovery(self):
        for updates in (
            {"hashRate": 0, "hashRate_1m": 2200, "hashRate_10m": 2200},
            {"hashRate": None, "hashRate_1m": 2200},
            {"coreVoltageActual": 21, "hashRate_1m": 2200},
            {"hashrateMonitor": {"asics": [{"domains": [0, 0, 0, 0]}]}},
            {"hashrateMonitor": {"asics": [{"domains": [250, 0, 250, 250]}]}},
            {"current": None}, {"current": float("nan")}, {"current": 25000},
        ):
            with self.subTest(updates=updates):
                healthy, reasons = self.check(healthy_info(**updates))
                self.assertFalse(healthy)
                self.assertTrue(reasons)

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
    def test_recovery_wait_preserves_explicit_lower_current_guard(self, get_info):
        class ClockEvent:
            now = 0.0

            def is_set(self):
                return False

            def wait(self, seconds):
                self.now += seconds
                return False

        clock = ClockEvent()
        # Sparse recovery polls still inherit the attached board's verified
        # current semantics, and never silently revert to the default 25/27 A.
        get_info.return_value = {
            key: value for key, value in healthy_info(current=13000).items()
            if key not in ("ASICModel", "boardVersion", "version")
        }
        with mock.patch("autotune.time.monotonic", side_effect=lambda: clock.now):
            recovered, _, reasons = autotune._wait_for_hashrate_recovery(
                "192.168.1.10", wait_seconds=30, stop_event=clock,
                expected_hashrate_ghs=1070, recovery_frequency=525, recovery_voltage=1150,
                policy=RecoveryPolicy(verify_seconds=10, boot_timeout_seconds=30, poll_seconds=5),
                output_current_policy=OutputCurrentPolicy(10, 12),
            )
        self.assertFalse(recovered)
        self.assertTrue(any("current" in reason for reason in reasons))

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
        self.assertEqual(tracker.runtime_max_frequency, 875)
        self.assertFalse(tracker.can_optimize(self.now + 59))
        self.assertTrue(tracker.can_optimize(self.now + 61))
        self.assertEqual(tracker.failed_profiles[0]["profile"], "900MHz/1250mV")

        restored = self.tracker()
        self.assertEqual(restored.runtime_max_frequency, 875)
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
        self.assertEqual(tracker.runtime_max_frequency, 875)

        changed = tracker.refresh(self.now + self.policy.quarantine_seconds + 1)

        self.assertTrue(changed)
        self.assertEqual(tracker.runtime_max_frequency, 1000)
        self.assertEqual(tracker.crash_count, 0)
        self.assertEqual(tracker.failed_profiles, [])

    def test_last_crash_marker_survives_expired_quarantine_and_process_restart(self):
        tracker = self.tracker()
        tracker.record_crash(
            CrashSignal("zero_hash", "test collapse"),
            failed_frequency=900,
            failed_voltage=1250,
            telemetry={},
            now=self.now,
        )

        restored = RecoveryTracker(
            self.policy,
            configured_max_frequency=1200,
            safe_frequency=525,
            safe_voltage=1150,
            state_path=self.state_path,
            event_path=self.event_path,
            now=self.now + self.policy.quarantine_seconds + 1,
        )

        self.assertEqual(restored.failed_profiles, [])
        self.assertEqual(restored.runtime_max_frequency, 1200)
        self.assertEqual(restored.last_crash_at, self.now)

    def test_restart_budget_is_sliding_window(self):
        tracker = self.tracker()
        tracker.record_restart(self.now)
        tracker.record_restart(self.now + 1)
        self.assertFalse(tracker.restart_allowed(self.now + 2))
        self.assertTrue(tracker.restart_allowed(self.now + 301))

    def test_safe_hold_survives_process_restart(self):
        tracker = self.tracker()
        tracker.mark_manual_hold("manual review required", healthy_info(), now=self.now)
        restored = self.tracker()
        self.assertTrue(restored.hold)
        self.assertIn("manual review", restored.hold_reason)
        self.assertFalse(restored.startup_release_allowed)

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

    def test_controller_start_releases_automatic_hold_but_preserves_constraints(self):
        tracker = self.tracker()
        tracker.record_crash(
            CrashSignal("regulator_off", "safe recovery pair collapsed"),
            525,
            1150,
            healthy_info(hashRate=0, coreVoltageActual=25),
            now=self.now,
        )
        tracker.record_restart(self.now)
        tracker.mark_failed(
            "restart budget exhausted (2 restart(s) per 3600s)",
            healthy_info(),
            now=self.now,
        )
        previous_cooldown = tracker.cooldown_until
        previous_last_crash = tracker.last_crash_at

        restored = self.tracker()
        self.assertTrue(restored.startup_release_allowed)
        self.assertTrue(
            restored.release_automatic_startup_hold(now=self.now + 1)
        )

        self.assertFalse(restored.hold)
        self.assertFalse(restored.startup_release_allowed)
        self.assertEqual(restored.crash_count, 0)
        self.assertEqual(restored.crash_budget_reset_at, self.now + 1)
        self.assertEqual(list(restored.restart_timestamps), [])
        self.assertEqual(restored.cooldown_until, previous_cooldown)
        self.assertEqual(restored.last_crash_at, previous_last_crash)
        self.assertEqual(len(restored.failed_profiles), 1)
        self.assertEqual(restored.effective_safe_point(self.now + 1), (525, 1150))
        self.assertEqual(restored.runtime_max_frequency, 525)

        persisted = self.tracker()
        self.assertFalse(persisted.hold)
        self.assertEqual(persisted.crash_count, 0)
        self.assertEqual(persisted.crash_budget_reset_at, self.now + 1)
        self.assertEqual(len(persisted.failed_profiles), 1)
        self.assertEqual(persisted.effective_safe_point(self.now + 1), (525, 1150))

        persisted.record_crash(
            CrashSignal("zero_hash", "new post-restart failure"),
            525,
            1175,
            healthy_info(hashRate=0),
            now=self.now + 2,
        )
        self.assertEqual(persisted.crash_count, 1)
        reloaded_after_new_crash = self.tracker()
        self.assertEqual(reloaded_after_new_crash.crash_count, 1)

    def test_controller_start_does_not_release_manual_hardware_hold(self):
        tracker = self.tracker()
        tracker.mark_manual_hold(
            "firmware hardware fault requires review",
            healthy_info(),
            now=self.now,
        )

        restored = self.tracker()
        self.assertFalse(
            restored.release_automatic_startup_hold(now=self.now + 1)
        )
        self.assertTrue(restored.hold)
        self.assertFalse(restored.startup_release_allowed)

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
        tracker.mark_manual_hold("manual review required", healthy_info(), now=self.now)

        tracker.clear(now=self.now + 1)

        self.assertFalse(tracker.hold)
        self.assertEqual(tracker.crash_count, 0)
        self.assertEqual(tracker.runtime_max_frequency, 1000)
        self.assertEqual(tracker.failed_profiles, [])
        self.assertEqual(tracker.last_crash_at, 0.0)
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

    def test_safe_snapshot_retains_only_sanitized_domain_diagnostics(self):
        snapshot = safe_telemetry_snapshot(
            healthy_info(
                hashrateMonitor={
                    "asics": [
                        {
                            "domains": [450, 445.5, 0, 452],
                            "errorCount": 123,
                            "poolSpecific": "must-not-leak",
                        }
                    ]
                }
            )
        )
        self.assertEqual(snapshot["domainHashrates"], [450.0, 445.5, 0.0, 452.0])
        self.assertEqual(snapshot["asicDomainErrorCount"], 123)
        self.assertNotIn("hashrateMonitor", snapshot)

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

        self.assertEqual(tracker.runtime_max_frequency, 875)
        self.assertEqual(tracker.crash_count, 1)
        self.assertFalse(tracker.clear(now=self.now + 1))


class AdaptiveRecoveryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_path, self.event_path = recovery_paths(
            self.temp_dir.name, "Gamma", "AA:BB:CC:DD:EE:FF"
        )
        self.now = time.time()
        self.policy = RecoveryPolicy(
            cooldown_seconds=60,
            max_crashes=5,
            derate_step_mhz=50,
            quarantine_seconds=600,
            policy_mode="adaptive",
            probation_healthy_windows=3,
            probation_release_step_mhz=5,
            regulator_alternate_voltage_delta_mv=25,
            escalation_containment_seconds=360,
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

    def test_regulator_constraint_releases_in_evidence_gated_steps(self):
        tracker = self.tracker()
        tracker.record_crash(
            CrashSignal("regulator_off", "vcore collapsed"),
            900,
            1200,
            healthy_info(hashRate=0, coreVoltageActual=0),
            environment={"temperature_c": 30.0},
            now=self.now,
        )

        self.assertEqual(tracker.runtime_max_frequency, 850)
        tracker.refresh(self.now + self.policy.cooldown_seconds + 1)
        for offset in range(3):
            tracker.note_qualified_window(
                850,
                1200,
                eligible=True,
                environment={"temperature_c": 31.0},
                now=self.now + self.policy.cooldown_seconds + 2 + offset,
            )

        self.assertEqual(tracker.runtime_max_frequency, 855)
        self.assertEqual(tracker.failed_profiles[0]["stage"], "probation")
        self.assertEqual(tracker.failed_profiles[0]["healthy_windows"], 0)

    def test_probation_hint_is_read_only_and_specific_to_the_active_boundary(self):
        tracker = self.tracker()
        tracker.record_crash(CrashSignal("power_fault", "trip"), 900, 1200, {}, now=self.now)
        now = self.now + 61
        tracker.refresh(now)
        self.assertEqual(tracker.probation_windows_remaining(850, 1200, now=now), 0)
        tracker.note_qualified_window(850, 1200, eligible=True, now=now)
        profile = tracker.failed_profiles[0]
        before = tracker.status_snapshot(now)
        self.assertEqual(tracker.probation_windows_remaining(850, 1200, now=now), 2)
        self.assertEqual(tracker.probation_windows_remaining(845, 1200, now=now), 0)
        self.assertEqual(tracker.probation_windows_remaining(850, 1205, now=now), 0)
        self.assertEqual(tracker.probation_windows_remaining(850, 1200, now=profile["expires_at"]), 0)
        self.assertEqual(tracker.status_snapshot(now), before)
        tracker.note_qualified_window(850, 1200, eligible=False, now=now + 1)
        self.assertEqual(tracker.probation_windows_remaining(850, 1200, now=now + 1), 0)

    def test_probation_hint_requires_adaptive_authority_and_no_other_block(self):
        tracker = self.tracker()
        tracker.record_crash(CrashSignal("power_fault", "trip"), 900, 1200, {}, now=self.now)
        now = self.now + 61
        tracker.refresh(now)
        tracker.note_qualified_window(850, 1200, eligible=True, now=now)
        for mode in ("legacy", "shadow"):
            with self.subTest(mode=mode), mock.patch.object(tracker, "policy", RecoveryPolicy(policy_mode=mode)):
                self.assertEqual(tracker.probation_windows_remaining(850, 1200, now=now), 0)
        with mock.patch.object(tracker, "hold", True):
            self.assertEqual(tracker.probation_windows_remaining(850, 1200, now=now), 0)
        with mock.patch.object(tracker, "cooldown_until", now + 1):
            self.assertEqual(tracker.probation_windows_remaining(850, 1200, now=now), 0)
        tracker.failed_profiles.append(dict(tracker.failed_profiles[0], legacy=True))
        self.assertEqual(tracker.probation_windows_remaining(850, 1200, now=now), 0)

    def test_regulator_constraint_quarantines_failed_voltage_pairing(self):
        tracker = self.tracker()
        tracker.record_crash(
            CrashSignal("regulator_off", "vcore collapsed"),
            900,
            1200,
            {},
            now=self.now,
        )
        profile = tracker.failed_profiles[0]
        profile["containment_until"] = self.now
        profile["probation_max_frequency_mhz"] = 1000
        tracker.cooldown_until = self.now
        tracker.runtime_max_frequency = tracker._recompute_runtime_cap(self.now + 1)

        failed_pair = tracker.authorize_candidate(900, 1200, now=self.now + 1)
        alternate_pair = tracker.authorize_candidate(900, 1225, now=self.now + 1)

        self.assertFalse(failed_pair.allowed)
        self.assertIsNone(failed_pair.required_min_voltage_mv)
        self.assertFalse(alternate_pair.allowed)

    def test_safe_hold_never_boosts_voltage_when_default_pair_failed(self):
        tracker = self.tracker()
        tracker.record_crash(
            CrashSignal("regulator_off", "safe-pair vcore collapsed"),
            525,
            1150,
            {},
            now=self.now,
        )
        tracker.mark_failed("automatic restart budget exhausted", {}, now=self.now)

        self.assertEqual(
            tracker.effective_safe_point(self.now + 1),
            (525, 1150),
        )
        configured_pair = tracker.authorize_candidate(
            525,
            1150,
            source="startup_recovery_profile",
            now=self.now + 1,
        )
        alternate_pair = tracker.authorize_candidate(
            525,
            1175,
            source="startup_recovery_profile",
            now=self.now + 1,
        )

        self.assertTrue(configured_pair.allowed)
        self.assertIsNone(configured_pair.required_min_voltage_mv)
        self.assertFalse(alternate_pair.allowed)
        snapshot = tracker.status_snapshot(self.now + 1)
        self.assertEqual(snapshot["configured_safe_voltage_mv"], 1150)
        self.assertEqual(snapshot["effective_safe_voltage_mv"], 1150)

    def test_cooler_weather_requires_twice_as_many_probation_windows(self):
        tracker = self.tracker()
        tracker.record_crash(
            CrashSignal("regulator_off", "vcore collapsed"),
            900,
            1200,
            {},
            environment={"temperature_c": 30.0},
            now=self.now,
        )
        tracker.refresh(self.now + self.policy.cooldown_seconds + 1)
        for offset in range(3):
            tracker.note_qualified_window(
                850,
                1200,
                eligible=True,
                environment={"temperature_c": 20.0},
                now=self.now + self.policy.cooldown_seconds + 2 + offset,
            )

        self.assertEqual(tracker.runtime_max_frequency, 850)
        self.assertEqual(tracker.failed_profiles[0]["healthy_windows"], 3)
        self.assertEqual(tracker.failed_profiles[0]["required_healthy_windows"], 6)

    def test_recurrent_fault_escalates_containment(self):
        tracker = self.tracker()
        tracker.record_crash(
            CrashSignal("regulator_off", "first"), 900, 1200, {}, now=self.now
        )
        tracker.record_crash(
            CrashSignal("regulator_off", "second"),
            905,
            1225,
            {},
            now=self.now + 100,
        )

        second = tracker.failed_profiles[-1]
        self.assertEqual(second["recurrence_count"], 2)
        self.assertEqual(
            second["containment_until"],
            self.now + 100 + self.policy.escalation_containment_seconds,
        )

    def test_version_one_state_migrates_without_releasing_legacy_cap(self):
        payload = {
            "version": 1,
            "updated_at": self.now,
            "runtime_max_frequency_mhz": 575,
            "cooldown_until": self.now - 1,
            "crash_count": 1,
            "last_crash_at": self.now - 100,
            "failed_profiles": [
                {
                    "timestamp": self.now - 100,
                    "frequency_mhz": 625,
                    "voltage_mv": 1150,
                    "reason": "regulator_off",
                    "expires_at": self.now + 500,
                }
            ],
            "restart_timestamps": [],
            "last_state": "normal",
            "hold_reason": "",
        }
        with open(self.state_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

        tracker = self.tracker()

        self.assertEqual(tracker.runtime_max_frequency, 575)
        self.assertTrue(tracker.failed_profiles[0]["legacy"])
        tracker.note_qualified_window(575, 1175, eligible=True, now=self.now + 1)
        self.assertEqual(tracker.runtime_max_frequency, 575)
        with open(self.state_path, "r", encoding="utf-8") as handle:
            migrated = json.load(handle)
        self.assertEqual(migrated["version"], 2)


class RecoveryOrchestrationTests(unittest.TestCase):
    def setUp(self):
        for target, value in (("autotune.configure_weather", None),
                              ("autotune.get_weather_snapshot", {"enabled": False, "valid": False})):
            weather = mock.patch(target, return_value=value)
            weather.start()
            self.addCleanup(weather.stop)
        fault_evidence = mock.patch("autotune._capture_regulator_fault_evidence", return_value={})
        fault_evidence.start()
        self.addCleanup(fault_evidence.stop)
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

    def test_headless_startup_helper_releases_hold_using_persisted_safe_pair(self):
        miner = {
            "nickname": "Gamma",
            "type": "bitaxe-BM1370-601",
            "ip": "192.168.1.10",
            "mac": "AA:BB:CC:DD:EE:FF",
            "min_freq": 1000,
            "max_freq": 1200,
            "min_volt": 1175,
            "max_volt": 1340,
            "recovery_freq": "",
            "recovery_volt": "",
            "enabled": True,
        }
        runtime_config = {
            "miners": [miner],
            "logs_dir": self.temp_dir.name,
            "crash_recovery_enabled": True,
            "recovery_policy_mode": "adaptive",
            "recovery_cooldown_seconds": 60,
            "recovery_quarantine_seconds": 600,
            "recovery_regulator_alternate_voltage_delta_mv": 25,
        }
        state_path, event_path = recovery_paths(
            self.temp_dir.name,
            miner["nickname"],
            miner["mac"],
        )
        seeded = RecoveryTracker(
            RecoveryPolicy.from_config(runtime_config),
            configured_max_frequency=miner["max_freq"],
            safe_frequency=525,
            safe_voltage=1150,
            state_path=state_path,
            event_path=event_path,
        )
        seeded.record_crash(
            CrashSignal("regulator_off", "safe pair collapsed"),
            525,
            1150,
            healthy_info(hashRate=0, coreVoltageActual=25),
        )
        seeded.mark_failed("restart budget exhausted (2 restart(s) per 3600s)")

        results = autotune.release_automatic_recovery_holds_for_enabled_miners(
            runtime_config
        )

        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["released"])
        self.assertEqual(results[0]["effective_safe_frequency_mhz"], 525)
        self.assertEqual(results[0]["effective_safe_voltage_mv"], 1150)
        restored = RecoveryTracker(
            RecoveryPolicy.from_config(runtime_config),
            configured_max_frequency=miner["max_freq"],
            safe_frequency=525,
            safe_voltage=1150,
            state_path=state_path,
            event_path=event_path,
        )
        self.assertFalse(restored.hold)
        self.assertEqual(restored.effective_safe_point(), (525, 1150))
        self.assertEqual(len(restored.failed_profiles), 1)

    @mock.patch("autotune.get_system_info")
    @mock.patch("autotune.get_asic_info")
    @mock.patch("autotune.apply_system_settings")
    def test_active_mode_without_passed_commission_receipt_performs_no_write(
        self, apply_settings, get_asic, get_info
    ):
        miner = {
            "nickname": "Gamma",
            "type": "Gamma",
            "ip": "192.168.1.10",
            "mac": "AA:BB:CC:DD:EE:FF",
            "min_freq": 1000,
            "max_freq": 1200,
            "start_freq": 1070,
            "min_volt": 1175,
            "max_volt": 1340,
            "start_volt": 1300,
            "max_temp": 70,
            "max_watts": 50,
            "max_vr_temp": 90,
            "max_error_pct": 1.25,
            "target_hashrate": 2400,
            "recovery_freq": 525,
            "recovery_volt": 1150,
            "enabled": True,
        }
        runtime_config = {
            "miners": [miner],
            "logs_dir": self.temp_dir.name,
            "hypertune_mode": "active",
            "hypertune_enabled": True,
            "hypertune_require_commission_for_active": True,
            "hypertune_commission_receipt_max_age_hours": 168,
            "hypertune_structured_logging_enabled": True,
            "crash_recovery_enabled": True,
            "recovery_safe_start_enabled": True,
            "enforce_safe_pairing": False,
        }
        get_asic.return_value = {"defaultFrequency": 525, "defaultVoltage": 1150}
        get_info.return_value = healthy_info(
            frequency=525,
            actualFrequency=525,
            coreVoltage=1150,
            hashRate=1070,
            expectedHashrate=1070,
        )
        messages = []

        with mock.patch("autotune.load_config", return_value=runtime_config):
            autotune.monitor_and_adjust(
                miner["ip"],
                miner["type"],
                5,
                lambda message, level: messages.append((message, level)),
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
                threading.Event(),
            )

        apply_settings.assert_not_called()
        self.assertTrue(
            any("Active mode start blocked" in message for message, _level in messages)
        )

    @mock.patch("autotune.get_system_info")
    @mock.patch("autotune.get_asic_info")
    @mock.patch("autotune.apply_system_settings")
    def test_active_start_preserves_safe_voltage_after_safe_pair_collapse(
        self, apply_settings, get_asic, get_info
    ):
        class StopAfterWait:
            def __init__(self):
                self.stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, _seconds):
                self.stopped = True
                return True

        miner = {
            "nickname": "Gamma",
            "type": "bitaxe-BM1370-601",
            "ip": "192.168.1.10",
            "mac": "AA:BB:CC:DD:EE:FF",
            "min_freq": 1000,
            "max_freq": 1200,
            "start_freq": 1070,
            "min_volt": 1175,
            "max_volt": 1340,
            "start_volt": 1300,
            "max_temp": 70,
            "max_watts": 50,
            "max_vr_temp": 90,
            "max_error_pct": 1.25,
            "target_hashrate": 2400,
            "recovery_freq": 525,
            "recovery_volt": 1150,
            "enabled": True,
        }
        runtime_config = {
            "miners": [miner],
            "logs_dir": self.temp_dir.name,
            "hypertune_mode": "active",
            "hypertune_enabled": True,
            "hypertune_require_commission_for_active": False,
            "hypertune_structured_logging_enabled": False,
            "crash_recovery_enabled": True,
            "recovery_safe_start_enabled": True,
            "recovery_startup_soak_seconds": 0,
            "recovery_cooldown_seconds": 0,
            "recovery_quarantine_seconds": 600,
            "recovery_policy_mode": "adaptive",
            "recovery_regulator_alternate_voltage_delta_mv": 25,
            "enforce_safe_pairing": False,
            "flatline_detection_enabled": False,
            "weather_tracking_enabled": False,
            "refresh_interval": 5,
            "autotune_settle_time": 0,
            "voltage_step": 5,
            "frequency_step": 5,
            "temp_tolerance": 2,
        }
        state_path, event_path = recovery_paths(
            self.temp_dir.name,
            miner["nickname"],
            miner["mac"],
        )
        seeded_tracker = RecoveryTracker(
            RecoveryPolicy.from_config(runtime_config),
            configured_max_frequency=miner["max_freq"],
            safe_frequency=miner["recovery_freq"],
            safe_voltage=miner["recovery_volt"],
            state_path=state_path,
            event_path=event_path,
        )
        seeded_tracker.record_crash(
            CrashSignal("regulator_off", "safe recovery pair collapsed"),
            failed_frequency=525,
            failed_voltage=1150,
            telemetry=healthy_info(hashRate=0, coreVoltageActual=25),
        )
        seeded_tracker.mark_failed("automatic restart budget exhausted", {})

        get_asic.return_value = {
            "defaultFrequency": 525,
            "defaultVoltage": 1150,
        }
        get_info.return_value = healthy_info()
        apply_settings.return_value = (True, "safe applied")
        messages = []

        with mock.patch("autotune.load_config", return_value=runtime_config):
            autotune.monitor_and_adjust(
                miner["ip"],
                miner["type"],
                5,
                lambda message, level: messages.append((message, level)),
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
                StopAfterWait(),
            )

        apply_settings.assert_called_once()
        self.assertEqual(apply_settings.call_args.args, (miner["ip"], 1150, 525))
        self.assertEqual(apply_settings.call_args.kwargs["output_current_policy"], OutputCurrentPolicy())
        self.assertFalse(
            any(
                "Adaptive recovery changed the startup profile" in message
                for message, _level in messages
            )
        )
        self.assertFalse(
            any(
                "Initial settings could not be applied" in message
                for message, _level in messages
            )
        )

    @mock.patch("autotune.get_system_info")
    @mock.patch("autotune.get_asic_info")
    @mock.patch("autotune.apply_system_settings")
    def test_active_restart_automatically_recommissions_matching_crash_receipt(
        self, apply_settings, get_asic, get_info
    ):
        class StopAfterWaits:
            def __init__(self, limit):
                self.now = time.time()
                self.limit = limit
                self.count = 0
                self.stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, seconds):
                self.now += seconds
                self.count += 1
                if self.count >= self.limit:
                    self.stopped = True
                return self.stopped

        miner = {
            "nickname": "Gamma",
            "type": "bitaxe-BM1370-601",
            "ip": "192.168.1.10",
            "mac": "AA:BB:CC:DD:EE:FF",
            "min_freq": 1000,
            "max_freq": 1200,
            "start_freq": 1070,
            "min_volt": 1175,
            "max_volt": 1340,
            "start_volt": 1300,
            "max_temp": 70,
            "max_watts": 50,
            "max_vr_temp": 90,
            "max_error_pct": 1.25,
            "target_hashrate": 2400,
            "recovery_freq": 525,
            "recovery_volt": 1150,
            "enabled": True,
        }
        runtime_config = {
            "miners": [miner],
            "logs_dir": self.temp_dir.name,
            "hypertune_mode": "active",
            "hypertune_enabled": True,
            "hypertune_require_commission_for_active": True,
            "hypertune_auto_recommission_after_crash": True,
            "hypertune_auto_recommission_retry_seconds": 60,
            "hypertune_auto_recommission_max_retry_seconds": 300,
            "hypertune_commission_receipt_max_age_hours": 168,
            "hypertune_commission_baseline_windows": 2,
            "hypertune_commission_confirmations": 2,
            "hypertune_commission_frequency_step_mhz": 5,
            "hypertune_commission_max_duration_seconds": 7200,
            "hypertune_structured_logging_enabled": False,
            "crash_recovery_enabled": True,
            "recovery_safe_start_enabled": True,
            "recovery_startup_soak_seconds": 0,
            "recovery_cooldown_seconds": 0,
            "recovery_quarantine_seconds": 600,
            "recovery_policy_mode": "adaptive",
            "recovery_probation_healthy_windows": 3,
            "recovery_probation_release_step_mhz": 5,
            "recovery_derate_step_mhz": 50,
            "enforce_safe_pairing": False,
            "flatline_detection_enabled": False,
            "weather_tracking_enabled": False,
            "refresh_interval": 5,
            "autotune_settle_time": 0,
            "voltage_step": 5,
            "frequency_step": 5,
            "temp_tolerance": 2,
        }

        crash_at = time.time() - 10
        state_path, event_path = recovery_paths(
            self.temp_dir.name,
            miner["nickname"],
            miner["mac"],
        )
        persisted_tracker = RecoveryTracker(
            RecoveryPolicy.from_config(runtime_config),
            configured_max_frequency=miner["max_freq"],
            safe_frequency=525,
            safe_voltage=1150,
            state_path=state_path,
            event_path=event_path,
        )
        persisted_tracker.record_crash(
            CrashSignal("regulator_off", "test regulator collapse"),
            failed_frequency=900,
            failed_voltage=1180,
            telemetry=healthy_info(
                frequency=900,
                actualFrequency=50,
                coreVoltage=1180,
                coreVoltageActual=25,
                hashRate=0,
                power=5,
            ),
            now=crash_at,
        )

        receipt_path = autotune._commission_receipt_path(
            miner["nickname"], miner["mac"], self.temp_dir.name
        )
        saved, _ = autotune._save_commission_receipt(
            receipt_path,
            {
                "version": autotune.COMMISSION_RECEIPT_VERSION,
                "issued_at_epoch": crash_at,
                "outcome": "invalidated",
                "reason": "Active authorization revoked after a crash",
                "crash_reason": "regulator_off",
                "failed_point": {
                    "frequency_mhz": 900,
                    "voltage_mv": 1180,
                },
                "configured_bounds": autotune._commission_bounds(miner),
            },
        )
        self.assertTrue(saved)

        live = healthy_info(
            frequency=525,
            actualFrequency=525,
            coreVoltage=1150,
            coreVoltageActual=1142,
            hashRate=1071,
            hashRate_1m=1071,
            expectedHashrate=1071,
            errorPercentage=0,
            domainHashrates=[268, 268, 268, 267],
        )

        def read_live(_host):
            live["uptimeSeconds"] = int(live.get("uptimeSeconds", 1000)) + 5
            return dict(live)

        def apply_live(_host, voltage, frequency, **_safety_options):
            live["frequency"] = int(frequency)
            live["actualFrequency"] = int(frequency)
            live["coreVoltage"] = int(voltage)
            live["coreVoltageActual"] = int(voltage) - 8
            expected = float(frequency) * 2.04
            live["expectedHashrate"] = expected
            live["hashRate"] = expected
            live["hashRate_1m"] = expected
            live["domainHashrates"] = [expected / 4.0] * 4
            return True, "applied"

        get_asic.return_value = {
            "defaultFrequency": 525,
            "defaultVoltage": 1150,
        }
        get_info.side_effect = read_live
        apply_settings.side_effect = apply_live
        messages = []

        stop = StopAfterWaits(40)
        with mock.patch("autotune.load_config", return_value=runtime_config), \
                mock.patch("autotune.time.time", side_effect=lambda: stop.now):
            autotune.monitor_and_adjust(
                miner["ip"],
                miner["type"],
                5,
                lambda message, level: messages.append((message, level)),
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
                stop,
            )

        self.assertTrue(any("Observation (10s, 2 samples)" in msg for msg, _ in messages))
        passed_receipt, error = autotune._load_commission_receipt(receipt_path)
        self.assertIsNone(error)
        self.assertEqual(passed_receipt["outcome"], "passed")
        self.assertEqual(
            passed_receipt["anchor_point"],
            {"frequency_mhz": 530, "voltage_mv": 1150},
        )
        self.assertTrue(
            any(
                "Automatic post-crash safe requalification passed" in message
                for message, _level in messages
            )
        )
        self.assertFalse(
            any("Active mode start blocked" in message for message, _level in messages)
        )

    @mock.patch("autotune.get_system_info")
    @mock.patch("autotune.get_asic_info")
    @mock.patch("autotune.apply_system_settings")
    def test_active_restart_reattaches_to_healthy_bridge_without_rewriting_anchor(
        self, apply_settings, get_asic, get_info
    ):
        class StopAfterWait:
            def __init__(self):
                self.stopped = False
                self.now = time.time()
                self.waits = 0

            def is_set(self):
                return self.stopped

            def wait(self, seconds):
                self.now += seconds
                self.waits += 1
                self.stopped = self.stopped or self.waits >= 20
                return self.stopped

        miner = {
            "nickname": "Gamma",
            "type": "Gamma",
            "ip": "192.168.1.10",
            "mac": "AA:BB:CC:DD:EE:FF",
            "min_freq": 1000,
            "max_freq": 1200,
            "start_freq": 1070,
            "min_volt": 1175,
            "max_volt": 1340,
            "start_volt": 1300,
            "max_temp": 70,
            "max_watts": 50,
            "max_vr_temp": 90,
            "max_error_pct": 1.25,
            "target_hashrate": 2400,
            "recovery_freq": 525,
            "recovery_volt": 1150,
            "enabled": True,
        }
        runtime_config = {
            "miners": [miner],
            "logs_dir": self.temp_dir.name,
            "hypertune_mode": "active",
            "hypertune_enabled": True,
            "hypertune_require_commission_for_active": True,
            "hypertune_commission_receipt_max_age_hours": 168,
            "hypertune_structured_logging_enabled": True,
            "crash_recovery_enabled": True,
            "recovery_safe_start_enabled": True,
            "recovery_startup_soak_seconds": 0,
            "enforce_safe_pairing": False,
            "flatline_detection_enabled": False,
            "refresh_interval": 10,
            "autotune_settle_time": 0,
            "voltage_step": 5,
            "frequency_step": 5,
            "temp_tolerance": 2,
        }
        live = healthy_info(
            ASICModel="BM1370",
            boardVersion="601",
            version="v2.14.2",
            frequency=575,
            actualFrequency=575,
            coreVoltage=1175,
            coreVoltageActual=1167,
            hashRate=1180,
            hashRate_1m=1175,
            expectedHashrate=1173,
            power=21.1,
            temp=53,
            vrTemp=58,
        )
        receipt = autotune._build_commission_receipt(
            {
                "outcome": "passed",
                "attached_point": {"frequency_mhz": 525, "voltage_mv": 1150},
                "anchor_point": {"frequency_mhz": 530, "voltage_mv": 1150},
                "trial_direction": "up",
                "completed_trials": 2,
                "successful_trials": 2,
                "required_confirmations": 2,
            },
            configured_bounds=autotune._commission_bounds(miner),
            recovery_point=OperatingPoint(525, 1150),
            system_info=live,
            session_id="commission-test",
        )
        receipt_path = autotune._commission_receipt_path(
            miner["nickname"], miner["mac"], self.temp_dir.name
        )
        saved, _ = autotune._save_commission_receipt(receipt_path, receipt)
        self.assertTrue(saved)
        get_asic.return_value = {"defaultFrequency": 525, "defaultVoltage": 1150}
        get_info.return_value = live
        clock = StopAfterWait()

        def apply_bridge(_host, _voltage, _frequency, **_safety_options):
            clock.stopped = True
            return True, "applied"

        apply_settings.side_effect = apply_bridge
        messages = []

        with mock.patch("autotune.load_config", return_value=runtime_config), mock.patch(
            "autotune.time.time", side_effect=lambda: clock.now
        ):
            autotune.monitor_and_adjust(
                miner["ip"],
                miner["type"],
                10,
                lambda message, level: messages.append((message, level)),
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
                clock,
            )

        self.assertEqual(
            [call.args for call in apply_settings.call_args_list],
            [(miner["ip"], 1175, 580)],
        )
        self.assertEqual(apply_settings.call_args.kwargs["output_current_policy"], OutputCurrentPolicy())
        self.assertTrue(
            any("safely reattached" in message for message, _level in messages)
        )

    @mock.patch("autotune.get_system_info")
    @mock.patch("autotune.get_asic_info")
    @mock.patch("autotune.apply_system_settings")
    def test_observe_mode_writes_only_when_persisted_recovery_requires_it(
        self, apply_settings, get_asic, get_info
    ):
        class StopAfterWait:
            def __init__(self):
                self.stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, _seconds):
                self.stopped = True
                return True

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
            "recovery_freq": 525,
            "recovery_volt": 1150,
            "enabled": True,
        }
        runtime_config = {
            "miners": [miner],
            "logs_dir": self.temp_dir.name,
            "hypertune_mode": "observe",
            "hypertune_enabled": True,
            "hypertune_structured_logging_enabled": True,
            "crash_recovery_enabled": True,
            "recovery_safe_start_enabled": True,
            "enforce_safe_pairing": False,
            "flatline_detection_enabled": False,
            "refresh_interval": 5,
            "autotune_settle_time": 0,
            "voltage_step": 5,
            "frequency_step": 5,
            "temp_tolerance": 2,
        }
        live = healthy_info(
            frequency=625,
            actualFrequency=625,
            coreVoltage=1150,
            hashRate=1275,
            expectedHashrate=1275,
        )
        get_asic.return_value = {"defaultFrequency": 525, "defaultVoltage": 1150}
        get_info.return_value = live

        with mock.patch("autotune.load_config", return_value=runtime_config):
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
                StopAfterWait(),
            )

        apply_settings.assert_not_called()
        event_directory = os.path.join(self.temp_dir.name, "structured", "events")
        event_files = [
            os.path.join(event_directory, name)
            for name in os.listdir(event_directory)
            if name.endswith(".jsonl")
        ]
        event_types = []
        for path in event_files:
            with open(path, "r", encoding="utf-8") as source:
                event_types.extend(
                    json.loads(line)["event"] for line in source if line.strip()
                )
        self.assertIn("attached_to_live_point", event_types)
        self.assertIn("window_completed", event_types)
        self.assertIn("decision", event_types)
        self.assertNotIn("setting_requested", event_types)

        # A persisted crash cooldown is a recovery action and remains
        # authoritative even though observe mode itself cannot write settings.
        state_path, event_path = recovery_paths(
            self.temp_dir.name, miner["nickname"], miner["mac"]
        )
        seeded_tracker = RecoveryTracker(
            RecoveryPolicy.from_config(runtime_config),
            configured_max_frequency=miner["max_freq"],
            safe_frequency=miner["recovery_freq"],
            safe_voltage=miner["recovery_volt"],
            state_path=state_path,
            event_path=event_path,
        )
        seeded_tracker.record_crash(
            CrashSignal("zero_hash", "seeded test crash"),
            failed_frequency=650,
            failed_voltage=1200,
            telemetry=healthy_info(hashRate=0),
            now=time.time(),
        )
        apply_settings.reset_mock()
        apply_settings.return_value = (True, "safe applied")

        with mock.patch("autotune.load_config", return_value=runtime_config):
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
                StopAfterWait(),
            )

        apply_settings.assert_called_once()
        self.assertEqual(apply_settings.call_args.args, (miner["ip"], 1150, 525))
        self.assertEqual(apply_settings.call_args.kwargs["output_current_policy"], OutputCurrentPolicy())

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
    @mock.patch("autotune.get_system_info")
    def test_new_hard_fault_during_verification_prevents_another_restart(self, get, apply_settings, restart):
        get.return_value = healthy_info(vrTemp=95)
        restart.return_value = "restart acknowledged"
        apply_settings.return_value = (True, "safe acknowledged")
        fault = CrashSignal("unsafe_recovery", "Regulator still hot", restart_recommended=False, manual_hold=True)
        recovered, _, reason = autotune._perform_crash_recovery(
            "192.0.2.10", self.tracker, CrashSignal("zero_hash", "stopped"),
            healthy_info(hashRate=0), 900, 1250, 1070, lambda *_: None, threading.Event(),
            poll_check=lambda sample: fault if sample["vrTemp"] >= 89 else None,
        )
        self.assertFalse(recovered)
        self.assertEqual(reason, fault.message)
        self.assertTrue(self.tracker.hold)
        self.assertFalse(self.tracker.startup_release_allowed)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(restart.call_count, 1)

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
        with mock.patch("autotune.load_config", return_value=runtime_config), mock.patch(
            "autotune.get_system_info", return_value=healthy_info()
        ):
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
    def test_invalid_or_zero_hash_and_missing_current_cannot_mask_overtemperature(
        self, apply_settings, get_asic, get_info
    ):
        class ClockStop:
            def __init__(self):
                self.now = time.time()
                self.waits = 0
                self.stopped = False

            def is_set(self):
                return self.stopped

            def set(self):
                self.stopped = True

            def wait(self, seconds):
                self.now += seconds
                self.waits += 1
                self.stopped = self.stopped or self.waits >= 4
                return self.stopped

        for telemetry_update in ({"current": None}, {"hashRate": None}, {"hashRate": 0}):
            with self.subTest(telemetry_update=telemetry_update):
                miner = {
                    "nickname": "Gamma", "type": "Gamma", "ip": "192.168.1.10",
                    "mac": "AA:BB:CC:DD:EE:FF", "min_freq": 500, "max_freq": 700,
                    "start_freq": 625, "min_volt": 1000, "max_volt": 1250,
                    "start_volt": 1150, "max_temp": 70, "max_watts": 50,
                    "max_vr_temp": 90, "max_error_pct": 1.25, "target_hashrate": 1400,
                    "recovery_freq": 525, "recovery_volt": 1150, "enabled": True,
                }
                runtime_config = {
                    "miners": [miner], "logs_dir": self.temp_dir.name,
                    "hypertune_mode": "active", "hypertune_enabled": True,
                    "hypertune_require_commission_for_active": False,
                    "recovery_safe_start_enabled": False, "crash_recovery_enabled": True,
                    "enforce_safe_pairing": False, "weather_tracking_enabled": False,
                    "flatline_detection_enabled": False, "refresh_interval": 10,
                    "autotune_settle_time": 0, "frequency_step": 25, "voltage_step": 5,
                }
                healthy = healthy_info(frequency=625, actualFrequency=625, expectedHashrate=1275)
                fault = {**healthy, "temp": 75, **telemetry_update}
                reads = [0]

                def read_info(_host):
                    reads[0] += 1
                    return dict(healthy if reads[0] == 1 else fault)

                clock = ClockStop()
                get_info.side_effect = read_info
                get_asic.return_value = {"defaultFrequency": 525, "defaultVoltage": 1150}
                apply_settings.reset_mock()

                def apply_point(_host, voltage, frequency, **_guards):
                    if frequency < 625:
                        clock.stopped = True
                    return True, "applied"

                apply_settings.side_effect = apply_point
                messages = []
                with mock.patch("autotune.load_config", return_value=runtime_config), mock.patch(
                    "autotune.time.time", side_effect=lambda: clock.now
                ):
                    autotune.monitor_and_adjust(
                        miner["ip"], miner["type"], 10,
                        lambda message, level: messages.append(message),
                        500, 700, 1000, 1250, 70, 50, 625, 1150, 90,
                        miner["mac"], miner["nickname"], clock,
                    )
                self.assertTrue(any("Safety limit exceeded" in message for message in messages), messages)
                self.assertTrue(any(call.args[2] < 625 for call in apply_settings.call_args_list))
                self.assertTrue(all(call.args[1] <= 1150 and call.args[2] <= 625
                                    for call in apply_settings.call_args_list))

    @mock.patch("autotune.get_system_info")
    @mock.patch("autotune.get_asic_info")
    @mock.patch("autotune.apply_system_settings")
    @mock.patch("autotune.restart_bitaxe", return_value="Error: offline test restart unavailable")
    def test_zero_hash_never_enters_the_upward_tuning_path(
        self, _restart, apply_settings, get_asic, get_info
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
            # This test isolates zero-hash orchestration. Active receipt gating
            # is covered separately and is intentionally disabled here.
            "hypertune_require_commission_for_active": False,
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
            "weather_tracking_enabled": False,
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

        # Every write remains the safe profile. Depending on how many diagnostic
        # clock reads occur during this bounded run, the persistence timer may
        # mature and legitimately re-apply that same profile as crash recovery.
        # Zero hash must never be interpreted as spare tuning headroom.
        self.assertGreaterEqual(apply_settings.call_count, 1)
        self.assertEqual(
            [call.args for call in apply_settings.call_args_list],
            [("192.168.1.10", 1150, 525)]
            * apply_settings.call_count,
        )


if __name__ == "__main__":
    unittest.main()


class ShareStallStreakTests(unittest.TestCase):
    def make_tracker(self, **policy_updates):
        policy = RecoveryPolicy(**policy_updates)
        return RecoveryTracker(policy, 1000, 525, 1150)

    def test_streak_survives_reboot_counter_reset_and_clears_on_progress(self):
        tracker = self.make_tracker(share_reject_storm_count=3)

        def stall_round(base_accepted, t0):
            self.assertIsNone(tracker.inspect(
                healthy_info(sharesAccepted=base_accepted, sharesRejected=0),
                1070, 1150, True, now=t0,
            ))
            signal = tracker.inspect(
                healthy_info(sharesAccepted=base_accepted, sharesRejected=3),
                1070, 1150, True, now=t0 + 300,
            )
            self.assertEqual(signal.reason, "share_stall")
            return signal

        first = stall_round(100, 1000)
        self.assertEqual(first.details["consecutive_stalls"], 1)
        # A stall-triggered reboot resets firmware counters to zero; that must
        # NOT clear the streak, so a persistently broken pool escalates.
        second = stall_round(0, 3000)
        self.assertEqual(second.details["consecutive_stalls"], 2)
        # Genuine accepted-share progress ends the streak.
        self.assertIsNone(tracker.inspect(
            healthy_info(sharesAccepted=0, sharesRejected=0),
            1070, 1150, True, now=5000,
        ))
        self.assertIsNone(tracker.inspect(
            healthy_info(sharesAccepted=1, sharesRejected=0),
            1070, 1150, True, now=5100,
        ))
        self.assertEqual(tracker.share_stall_streak, 0)
        third = stall_round(1, 6000)
        self.assertEqual(third.details["consecutive_stalls"], 1)
