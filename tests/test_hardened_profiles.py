import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from hardened_profiles import HardenedProfileRegistry, HardeningPolicy, _FileWriter
from capabilities import OutputCurrentPolicy


DEVICE_CONTEXT = {
    "capability_id": "bitaxe-gamma-600",
    "asic_model": "BM1370",
    "board_version": "601",
    "firmware_version": "v2.14.2",
    "firmware_major": 2,
    "asic_count": 1,
    "fingerprint": "firmware-context-a",
}


def observation(
    *,
    hashrate=2100.0,
    p10=2050.0,
    error=0.2,
    power=35.0,
    asic_temp=58.0,
    vr_temp=70.0,
    outdoor=30.0,
    humidity=30.0,
    frequency=1000.0,
    voltage=1250.0,
    valid=True,
    fault=False,
    paused=False,
    domain_ratio=0.92,
    collapsed=(),
    yield_ratio=0.95,
    output_current=22.0,
    current_p95=22.5,
    current_max=23.0,
    current_slope=0.05,
    window_duration=60.0,
    window_kind="qualification",
):
    return SimpleNamespace(
        valid=valid,
        mining_paused=paused,
        fault_active=fault,
        median_hashrate_ghs=hashrate,
        p10_hashrate_ghs=p10,
        hashrate_mad_ghs=20.0,
        actual_frequency_mhz=frequency,
        actual_voltage_mv=voltage,
        asic_temp_c=asic_temp,
        vr_temp_c=vr_temp,
        power_w=power,
        output_current_a=output_current,
        output_current_p95_a=current_p95,
        output_current_max_a=current_max,
        output_current_slope_a_per_min=current_slope,
        window_duration_seconds=window_duration,
        window_kind=window_kind,
        error_pct=error,
        min_input_voltage_mv=5200.0,
        expected_yield_ratio=yield_ratio,
        domain_min_median_ratio=domain_ratio,
        collapsed_domain_indexes=collapsed,
        joules_per_th=power / (hashrate / 1000.0),
        fan_speed_pct=80.0,
        fan_rpm=5000.0,
        outdoor_temperature_c=outdoor,
        outdoor_humidity_pct=humidity,
        outdoor_dew_point_c=10.0,
        asic_outdoor_delta_c=asic_temp - outdoor,
        vr_outdoor_delta_c=vr_temp - outdoor,
        weather_valid_ratio=1.0 if outdoor is not None else 0.0,
    )


class HardenedProfileRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, "hardened.json")
        self.policy = HardeningPolicy(
            min_eligible_windows=2,
            min_recent_eligible_windows=1,
            soak_seconds=120.0,
            required_distinct_days=1,
            required_restart_tests=1,
            post_restart_soak_seconds=60.0,
            restart_reconnect_timeout_seconds=120.0,
            auto_restart_tests_enabled=True,
            restart_test_interval_seconds=0.0,
            max_network_gap_seconds=300.0,
            failure_probation_seconds=0.0,
            recovery_soak_seconds=60.0,
            weather_guardband_c=2.0,
            min_weather_span_c=4.0,
            max_profile_age_seconds=86400.0,
            restore_min_level="restart_qualified",
        )
        self.registry = self.make_registry()
        self.point = {"frequency_mhz": 1000, "voltage_mv": 1250}

    def make_registry(self):
        return HardenedProfileRegistry(self.path, "mac:00005e0053ab", DEVICE_CONTEXT, "garage-summer", self.policy)

    def tearDown(self):
        _FileWriter.for_path(self.path).flush()
        self.temp.cleanup()

    def record(
        self,
        *,
        now,
        outdoor=30.0,
        window_id=None,
        point=None,
        obs=None,
    ):
        point = point or self.point
        obs = obs or observation(
            outdoor=outdoor,
            frequency=point["frequency_mhz"],
            voltage=point["voltage_mv"],
        )
        return self.registry.observe(
            point,
            obs,
            window_seconds=60.0,
            session_id="session-a",
            window_id=window_id or f"window-{now}",
            environment_bucket=f"outdoor-{round(outdoor):+03d}C",
            max_asic_temp_c=65.0,
            max_vr_temp_c=89.0,
            max_power_w=44.0,
            max_error_pct=1.0,
            min_input_voltage_mv=4750.0,
            now=now,
        )

    def soak_qualify(self):
        self.record(now=1000.0, outdoor=27.0)
        self.record(now=1060.0, outdoor=33.0)
        return self.registry.mark_optimizer_qualified(
            self.point,
            "maximum",
            summary={"robust_hashrate_ghs": 2100.0},
            environment_bucket="outdoor-+30C",
            session_id="session-a",
            criteria_version="criteria-test",
            now=1061.0,
        )

    def restart_qualify(self):
        self.soak_qualify()
        test_id = self.registry.begin_restart_test(
            self.point,
            source="test",
            now=1070.0,
        )
        self.assertIsNotNone(test_id)
        self.registry.note_planned_reconnect(
            self.point,
            self.point,
            session_id="session-a",
            now=1080.0,
        )
        result = self.record(now=1140.0, outdoor=30.0)
        self.assertEqual(result["profile"]["level"], "restart_qualified")
        return result

    def test_persists_environment_and_performance_evidence(self):
        first = self.record(now=1000.0, outdoor=27.0)
        second = self.record(now=1060.0, outdoor=33.0)

        self.assertTrue(first["eligible"])
        self.assertEqual(second["profile"]["eligible_windows"], 2)
        self.assertEqual(second["profile"]["weather"]["temperature_c_min"], 27.0)
        self.assertEqual(second["profile"]["weather"]["temperature_c_max"], 33.0)
        self.assertAlmostEqual(
            second["profile"]["performance"]["hashrate_median_ghs"], 2100.0
        )
        self.assertEqual(
            second["profile"]["performance"]["output_current_max_a"], 23.0
        )
        _FileWriter.for_path(self.path).flush()
        self.assertTrue(os.path.exists(self.path))
        with open(self.path, "r", encoding="utf-8") as handle:
            persisted = json.load(handle)
        self.assertEqual(persisted["device_id"], "mac:00005e0053ab")

    def on_disk(self):
        with open(self.path, "r", encoding="utf-8") as handle:
            return json.load(handle)["updated_at_epoch"]

    def stalled_disk(self):
        """A disk that holds every synced write until released."""
        busy, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def fsync(_):
            busy.set()
            release.wait(10)
        return patch("hardened_profiles.os.fsync", fsync), busy, release

    def test_a_stalled_disk_does_not_hold_the_poll_loop(self):
        """December 27, 06:20: a 13.6 second pause at the end of a window threw away a clock test."""
        disk, busy, release = self.stalled_disk()
        with disk:
            for now in (1000.0, 1060.0, 1120.0):
                started = time.monotonic()
                self.assertTrue(self.record(now=now)["persisted"])
                self.assertLess(time.monotonic() - started, 2)
                self.assertTrue(busy.wait(5))
            self.assertFalse(os.path.exists(self.path))
            release.set()
            _FileWriter.for_path(self.path).flush()
        self.assertEqual(self.on_disk(), 1120.0)

    def test_refreshing_both_qualifications_does_not_wait_for_the_window_write(self):
        for kind in ("maximum", "efficient"):
            self.registry.mark_optimizer_qualified(self.point, kind, now=1000.0)
        disk, busy, release = self.stalled_disk()
        with disk, ThreadPoolExecutor(1) as executor:
            try:
                self.record(now=1060.0)
                self.assertTrue(busy.wait(5))
                for kind in ("maximum", "efficient"):
                    refresh = executor.submit(
                        self.registry.mark_optimizer_qualified, self.point, kind,
                        summary={"robust_hashrate_ghs": 2120.0}, now=1060.0,
                    )
                    refresh.result(timeout=2)
                self.assertEqual(self.on_disk(), 1000.0)
            finally:
                release.set()
        reloaded = self.make_registry()._profile(self.point, create=False)
        self.assertEqual(reloaded["evidence"]["eligible_windows"], 1)
        for kind in ("maximum", "efficient"):
            saved = reloaded["optimizer_qualifications"][kind]
            self.assertEqual(saved["qualified_at_epoch"], 1060.0)
            self.assertEqual(saved["summary"]["robust_hashrate_ghs"], 2120.0)

    def test_new_and_critical_qualifications_still_wait_for_disk(self):
        def check(now, expected, **metadata):
            with patch.object(_FileWriter, "write", return_value=None) as write:
                self.registry.mark_optimizer_qualified(self.point, "maximum", now=now, **metadata)
                self.assertIs(write.call_args.kwargs["wait"], expected)

        check(1000, True)
        check(1060, False)
        check(1120, True, session_id="next")
        check(1180, True, session_id="next", criteria_version="new")
        self.registry.record_failure(self.point, "regulator_off", now=1200)
        check(1240, True, session_id="next", criteria_version="new")
        self.registry.last_error = "disk full"
        check(1300, True, session_id="next", criteria_version="new")
        context = dict(session_id="next", criteria_version="new", environment_bucket="warmer")
        check(1360, True, **context)
        check(1420, False, **context)
        self.registry._context()["restore_request"] = {"status": "pending"}
        check(1480, True, **context)

    def test_pending_test_keeps_repeated_qualification_synchronous(self):
        self.soak_qualify()
        self.registry.begin_restart_test(self.point, source="test", now=1070.0)
        with patch.object(_FileWriter, "write", return_value=None) as write:
            self.registry.mark_optimizer_qualified(
                self.point, "maximum", environment_bucket="outdoor-+30C",
                session_id="session-a", criteria_version="criteria-test", now=1080.0,
            )
        self.assertTrue(write.call_args.kwargs["wait"])

    def test_a_write_that_must_finish_waits_and_is_never_replaced_by_an_older_one(self):
        disk, busy, release = self.stalled_disk()
        with disk:
            self.record(now=1000.0)
            self.assertTrue(busy.wait(5))
            self.record(now=1060.0)
            threading.Timer(.3, release.set).start()
            started = time.monotonic()
            self.assertTrue(self.registry._save(1200.0))
            self.assertGreater(time.monotonic() - started, .2)
            self.assertEqual(self.on_disk(), 1200.0)
            _FileWriter.for_path(self.path).flush()
        self.assertEqual(self.on_disk(), 1200.0)

    def test_a_failed_background_write_is_reported_and_then_retried_at_once(self):
        with patch("hardened_profiles.os.replace", side_effect=OSError("disk full")):
            self.record(now=1000.0)
            _FileWriter.for_path(self.path).flush()
            self.assertFalse(self.record(now=1060.0)["persisted"])
            self.assertIn("disk full", self.registry.last_error)
        self.assertTrue(self.record(now=1120.0)["persisted"])
        self.assertIsNone(self.registry.last_error)
        self.assertEqual(self.on_disk(), 1120.0)
        self.assertEqual(os.listdir(self.temp.name), ["hardened.json"])

    def test_a_new_worker_reads_what_the_last_one_was_still_writing(self):
        disk, busy, release = self.stalled_disk()
        with disk:
            self.record(now=1000.0)
            self.assertTrue(busy.wait(5))
            threading.Timer(.3, release.set).start()
            again = self.make_registry()
        self.assertEqual(again.data["updated_at_epoch"], 1000.0)

    def test_saves_from_many_windows_and_reloads_end_with_the_newest(self):
        for n in range(40):
            self.record(now=1000.0 + 60 * n)
            if n % 5 == 0:
                self.assertEqual(self.make_registry().data["updated_at_epoch"], 1000.0 + 60 * n)
        self.assertEqual(self.make_registry().data["updated_at_epoch"], 1000.0 + 60 * 39)

    def test_a_save_while_the_process_stops_is_written_directly(self):
        with patch("hardened_profiles.ThreadPoolExecutor.submit", side_effect=RuntimeError("shutdown")):
            self.assertTrue(self.record(now=1000.0)["persisted"])
        self.assertEqual(self.on_disk(), 1000.0)

    def test_a_pending_test_is_on_disk_before_the_worker_goes_on(self):
        self.soak_qualify()
        self.registry.begin_restart_test(self.point, source="test", now=1070.0)
        with patch.object(_FileWriter, "write", return_value=None) as write:
            self.record(now=1140.0)
        self.assertTrue(write.call_args.kwargs["wait"])

    def test_optimizer_soak_and_restart_accreditation_are_distinct(self):
        qualified = self.soak_qualify()
        self.assertEqual(qualified["level"], "soak_qualified")
        ready, reason = self.registry.should_start_restart_test(
            self.point, now=1070.0
        )
        self.assertTrue(ready)
        self.assertIn("needs 1 restart test", reason)

        final = self.restart_qualify()
        self.assertEqual(
            final["profile"]["restart_tests"]["passed_after_failure"], 1
        )
        ready, _ = self.registry.should_start_restart_test(
            self.point, now=1200.0
        )
        self.assertFalse(ready)

    def test_planned_restart_must_return_to_exact_profile(self):
        self.soak_qualify()
        self.registry.begin_restart_test(
            self.point, source="test", now=1070.0
        )
        result = self.registry.note_planned_reconnect(
            self.point,
            {"frequency_mhz": 975, "voltage_mv": 1250},
            now=1080.0,
        )
        self.assertIsNone(result["restart_tests"]["pending"])
        self.assertEqual(
            result["restart_tests"]["recent"][-1]["outcome"], "failed"
        )

    def test_restart_test_times_out_without_verified_reconnect(self):
        self.soak_qualify()
        self.registry.begin_restart_test(
            self.point, source="test", now=1070.0
        )
        self.registry.should_start_restart_test(self.point, now=1191.0)
        status = self.registry.status(
            current_point=self.point, now=1191.0
        )["current_profile"]
        self.assertIsNone(status["restart_tests"]["pending"])
        self.assertEqual(
            status["restart_tests"]["recent"][-1]["failure_reason"],
            "planned restart did not produce a verified reconnect before the timeout",
        )

    def test_failure_resets_selection_facing_evidence_and_qualification(self):
        self.restart_qualify()
        failed = self.registry.record_failure(
            self.point,
            "regulator_off",
            environment={"temperature_c": 31.0},
            now=1200.0,
        )
        self.assertEqual(failed["level"], "candidate")
        self.assertEqual(failed["since_failure_windows"], 0)
        self.assertEqual(failed["performance"]["sample_count"], 0)
        self.assertEqual(failed["weather"]["valid_windows"], 0)
        self.assertFalse(failed["recovery_eligible"])

    def test_hard_limits_reject_bad_windows(self):
        result = self.record(
            now=1000.0,
            obs=observation(
                error=5.0,
                asic_temp=66.0,
                frequency=1000.0,
                voltage=1250.0,
                collapsed=(2,),
            ),
        )
        self.assertFalse(result["eligible"])
        self.assertIn("error_limit", result["reasons"])
        self.assertIn("asic_temperature_limit", result["reasons"])
        self.assertIn("collapsed_domain", result["reasons"])
        self.assertEqual(result["profile"]["eligible_windows"], 0)

    def test_diagnostic_window_cannot_accrue_soak_or_restart_evidence(self):
        self.soak_qualify()
        self.registry.begin_restart_test(self.point, source="test", now=1070.0)
        self.registry.note_planned_reconnect(self.point, self.point, now=1080.0)
        result = self.record(
            now=1140.0,
            obs=observation(window_duration=30.0, window_kind="diagnostic"),
        )
        self.assertFalse(result["eligible"])
        self.assertIn("diagnostic_window", result["reasons"])
        self.assertEqual(result["profile"]["eligible_windows"], 2)
        self.assertEqual(result["profile"]["restart_tests"]["passed_after_failure"], 0)

    def test_short_qualification_window_only_credits_actual_duration(self):
        self.record(now=1000.0, obs=observation(window_duration=30.0))
        profile = self.registry._profile(self.point)
        self.assertEqual(profile["evidence"]["eligible_seconds"], 30.0)
        self.assertEqual(
            profile["evidence"]["recent_samples"][-1]["credited_duration_seconds"],
            30.0,
        )

    def test_invalid_measured_window_duration_is_ineligible(self):
        for index, duration in enumerate((0.0, -1.0, float("nan"), float("inf"), "bad")):
            with self.subTest(duration=duration):
                result = self.record(
                    now=1000.0 + index,
                    obs=observation(window_duration=duration),
                )
                self.assertFalse(result["eligible"])
                self.assertIn("window_duration_invalid", result["reasons"])
                self.assertEqual(result["profile"]["eligible_windows"], 0)

    def test_gamma_current_evidence_must_be_complete_finite_and_positive(self):
        index = 0
        for field in ("output_current", "current_p95", "current_max", "current_slope"):
            for value in (None, float("nan"), float("inf")):
                with self.subTest(field=field, value=value):
                    index += 1
                    result = self.record(now=1000.0 + index, obs=observation(**{field: value}))
                    self.assertFalse(result["eligible"])
                    self.assertIn("output_current_telemetry_invalid", result["reasons"])
        for value in (0.0, -0.25):
            result = self.record(now=1100.0 + value, obs=observation(output_current=value))
            self.assertIn("output_current_telemetry_invalid", result["reasons"])

    def test_current_peaks_reject_hardening_despite_safe_mean_and_watts(self):
        for peak, reason in (
            (25.0, "output_current_headroom"),
            (27.0, "output_current_hard_limit"),
        ):
            with self.subTest(peak=peak):
                result = self.record(now=1000.0 + peak, obs=observation(current_max=peak))
                self.assertFalse(result["eligible"])
                self.assertIn(reason, result["reasons"])
                self.assertEqual(result["profile"]["eligible_windows"], 0)

    def test_inconsistent_current_statistics_are_not_qualification_evidence(self):
        result = self.record(now=1000.0, obs=observation(current_max=21.0))
        self.assertFalse(result["eligible"])
        self.assertIn("output_current_telemetry_inconsistent", result["reasons"])

    def test_unverified_board_does_not_inherit_gamma_current_semantics(self):
        context = {**DEVICE_CONTEXT, "board_version": "602"}
        self.registry = HardenedProfileRegistry(
            self.path, "mac:00005e0053ab", context, "garage-summer", self.policy
        )
        result = self.record(now=1000.0, obs=observation(output_current=None, current_max=None))
        self.assertTrue(result["eligible"])

    def test_stricter_current_policy_is_respected_and_gets_separate_context(self):
        original_context = self.registry.context_id
        self.registry = HardenedProfileRegistry(
            self.path, "mac:00005e0053ab", DEVICE_CONTEXT, "garage-summer", self.policy,
            output_current_policy=OutputCurrentPolicy(warning_a=23.0, hard_limit_a=24.0),
        )
        self.assertNotEqual(self.registry.context_id, original_context)
        result = self.record(now=1000.0)
        self.assertFalse(result["eligible"])
        self.assertIn("output_current_headroom", result["reasons"])

    def test_legacy_currentless_profiles_are_retained_but_not_reaccredited(self):
        self.restart_qualify()
        with open(self.path, "r", encoding="utf-8") as handle:
            persisted = json.load(handle)
        context = persisted["contexts"].pop(self.registry.context_id)
        legacy_payload = {
            "capability_fingerprint": DEVICE_CONTEXT["fingerprint"],
            **{key: DEVICE_CONTEXT[key] for key in (
                "capability_id", "firmware_version", "asic_model", "board_version", "asic_count"
            )},
            "cooling_profile": "garage-summer",
        }
        legacy_id = hashlib.sha256(json.dumps(
            legacy_payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")).hexdigest()[:20]
        context["context_id"] = legacy_id
        context.pop("qualification_evidence_version", None)
        for profile in context["profiles"].values():
            for sample in profile["evidence"]["recent_samples"]:
                for key in list(sample):
                    if key.startswith("output_current_"):
                        sample.pop(key)
        persisted["contexts"][legacy_id] = context
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(persisted, handle)
        reloaded = HardenedProfileRegistry(
            self.path, "mac:00005e0053ab", DEVICE_CONTEXT, "garage-summer", self.policy
        )
        self.assertIn(legacy_id, reloaded.data["contexts"])
        self.assertEqual(reloaded.status(now=1200.0)["profile_count"], 0)

    def test_restore_selection_requires_guarded_weather_match(self):
        self.restart_qualify()
        self.registry.request_recovery_restore(
            {"frequency_mhz": 1100, "voltage_mv": 1300},
            "unexpected_reset",
            now=1200.0,
        )
        selected = self.registry.choose_restore_target(
            outdoor_temperature_c=30.0,
            runtime_max_frequency_mhz=1050,
            max_voltage_mv=1300,
            now=1201.0,
        )
        self.assertEqual(selected["point"], self.point)

        # A fresh request at the edge of the observed range must not consume
        # the configured 2C safety margin.
        self.registry.request_recovery_restore(
            {"frequency_mhz": 1100, "voltage_mv": 1300},
            "unexpected_reset",
            now=1210.0,
        )
        selected = self.registry.choose_restore_target(
            outdoor_temperature_c=33.0,
            runtime_max_frequency_mhz=1050,
            max_voltage_mv=1300,
            now=1211.0,
        )
        self.assertIsNone(selected)

    def test_failed_exact_point_is_never_selected_for_its_restore_request(self):
        self.restart_qualify()
        self.registry.request_recovery_restore(
            self.point,
            "regulator_off",
            now=1200.0,
        )
        selected = self.registry.choose_restore_target(
            outdoor_temperature_c=30.0,
            runtime_max_frequency_mhz=1050,
            max_voltage_mv=1300,
            now=1201.0,
        )
        self.assertIsNone(selected)

    def test_restore_steps_prepare_voltage_before_clock(self):
        step = self.registry.next_restore_point(
            {"frequency_mhz": 525, "voltage_mv": 1150},
            self.point,
            runtime_max_frequency_mhz=1200,
            max_voltage_mv=1340,
        )
        self.assertEqual(
            step, {"frequency_mhz": 525, "voltage_mv": 1160}
        )

        step = self.registry.next_restore_point(
            {"frequency_mhz": 525, "voltage_mv": 1250},
            self.point,
            runtime_max_frequency_mhz=1200,
            max_voltage_mv=1340,
        )
        self.assertEqual(
            step, {"frequency_mhz": 550, "voltage_mv": 1250}
        )

    def test_successful_recovery_soak_completes_restore_request(self):
        self.restart_qualify()
        self.registry.request_recovery_restore(
            {"frequency_mhz": 1100, "voltage_mv": 1300},
            "unexpected_reset",
            now=1200.0,
        )
        selected = self.registry.choose_restore_target(
            outdoor_temperature_c=30.0,
            runtime_max_frequency_mhz=1050,
            max_voltage_mv=1300,
            now=1201.0,
        )
        self.assertIsNotNone(selected)
        self.registry.begin_recovery_soak(
            self.point, session_id="session-a", now=1210.0
        )
        result = self.record(now=1270.0, outdoor=30.0)
        self.assertIn(
            result["profile"]["level"],
            {"recovery_certified", "environment_hardened"},
        )
        self.assertEqual(
            self.registry.restore_request()["status"], "completed"
        )

    def test_firmware_and_cooling_contexts_are_isolated(self):
        self.record(now=1000.0)
        changed_context = dict(DEVICE_CONTEXT)
        changed_context["firmware_version"] = "v3.0.0"
        changed_context["fingerprint"] = "firmware-context-b"
        other = HardenedProfileRegistry(
            self.path,
            "mac:00005e0053ab",
            changed_context,
            "garage-summer",
            self.policy,
        )
        status = other.status(now=1100.0)
        self.assertEqual(status["profile_count"], 0)
        self.assertNotEqual(status["context_id"], self.registry.context_id)

        changed_cooling = HardenedProfileRegistry(
            self.path,
            "mac:00005e0053ab",
            DEVICE_CONTEXT,
            "replacement-heatsink",
            self.policy,
        )
        self.assertEqual(changed_cooling.status(now=1100.0)["profile_count"], 0)
        self.assertNotEqual(changed_cooling.context_id, self.registry.context_id)

        original = HardenedProfileRegistry(
            self.path,
            "mac:00005e0053ab",
            DEVICE_CONTEXT,
            "garage-summer",
            self.policy,
        )
        self.assertEqual(original.status(now=1100.0)["profile_count"], 1)

    def test_duplicate_window_is_not_double_counted(self):
        self.record(now=1000.0, window_id="same")
        duplicate = self.record(now=1001.0, window_id="same")
        self.assertFalse(duplicate["recorded"])
        self.assertEqual(duplicate["reason"], "duplicate_window")
        self.assertEqual(duplicate["profile"]["eligible_windows"], 1)

    def test_short_router_outage_preserves_but_does_not_add_to_soak(self):
        self.record(now=1000.0)
        self.record(now=1060.0)
        preserved = self.registry.note_network_reconnect(
            self.point,
            self.point,
            outage_seconds=130.0,
            now=1190.0,
        )
        self.assertTrue(preserved)
        before = self.registry.status(
            current_point=self.point, now=1190.0
        )["current_profile"]
        self.assertEqual(before["eligible_hours"], round(120.0 / 3600.0, 3))

        after = self.record(now=1250.0)
        self.assertEqual(after["profile"]["eligible_windows"], 3)
        self.assertEqual(
            after["profile"]["longest_continuous_hours"],
            round(180.0 / 3600.0, 3),
        )

    def test_long_router_outage_breaks_continuous_soak(self):
        self.record(now=1000.0)
        self.record(now=1060.0)
        preserved = self.registry.note_network_reconnect(
            self.point,
            self.point,
            outage_seconds=301.0,
            now=1361.0,
        )
        self.assertFalse(preserved)
        after = self.record(now=1421.0)
        self.assertEqual(
            after["profile"]["since_failure_longest_continuous_hours"],
            round(120.0 / 3600.0, 3),
        )


if __name__ == "__main__":
    unittest.main()
