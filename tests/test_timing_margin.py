import json
import os
import tempfile
import time
import unittest

from hypertune import OperatingPoint, TuningObservation
from timing_margin import TimingMarginController, TimingMarginPolicy

BASE_TIME = time.time()


def observation(
    frequency=895,
    voltage=1175,
    *,
    actual_voltage=None,
    hashrate=1350.0,
    expected=1825.0,
    error=0.0,
    domain_ratio=0.0,
    collapsed=(3,),
    fan=70.0,
    fan_rpm=7000.0,
    fan_auto=True,
    power=29.0,
    temp=53.0,
    vr_temp=65.0,
    temp_slope=0.0,
    vr_slope=0.0,
    input_mv=5190.0,
    outdoor=23.0,
):
    actual_voltage = (
        float(voltage - 8) if actual_voltage is None else float(actual_voltage)
    )
    spread = 1.0 - domain_ratio if domain_ratio is not None else None
    return TuningObservation(
        point=OperatingPoint(frequency, voltage),
        mean_hashrate_ghs=hashrate,
        median_hashrate_ghs=hashrate,
        p10_hashrate_ghs=hashrate * 0.95,
        hashrate_mad_ghs=10.0,
        actual_frequency_mhz=float(frequency),
        actual_voltage_mv=actual_voltage,
        expected_hashrate_ghs=expected,
        error_pct=error,
        power_w=power,
        joules_per_th=power * 1000.0 / hashrate,
        asic_temp_c=temp,
        vr_temp_c=vr_temp,
        asic_temp_slope_c_per_min=temp_slope,
        vr_temp_slope_c_per_min=vr_slope,
        power_slope_w_per_min=0.0,
        min_input_voltage_mv=input_mv,
        fan_speed_pct=fan,
        fan_rpm=fan_rpm,
        fan_auto=fan_auto,
        domain_spread_ratio=spread,
        domain_hashrates_ghs=(450.0, 450.0, 450.0, 0.0)
        if collapsed
        else (440.0, 430.0, 445.0, 435.0),
        domain_p10_hashrates_ghs=(430.0, 430.0, 430.0, 0.0)
        if collapsed
        else (420.0, 415.0, 425.0, 418.0),
        domain_near_zero_ratios=(0.0, 0.0, 0.0, 1.0)
        if collapsed
        else (0.0, 0.0, 0.0, 0.0),
        domain_min_max_ratio=domain_ratio,
        domain_min_median_ratio=domain_ratio,
        collapsed_domain_indexes=collapsed,
        accepted_delta=3,
        rejected_delta=0,
        valid=True,
        mining_paused=False,
        fault_active=False,
        outdoor_temperature_c=outdoor,
        weather_valid_ratio=1.0,
    )


def controller(policy=None, store_path="", device_context=None):
    return TimingMarginController(
        policy or TimingMarginPolicy(),
        min_frequency=575,
        max_frequency=1200,
        min_voltage=1175,
        max_voltage=1340,
        frequency_step_mhz=5,
        max_temperature_c=65.0,
        max_power_w=44.0,
        max_vr_temperature_c=89.0,
        max_error_pct=1.0,
        initial_point=OperatingPoint(895, 1175),
        store_path=store_path,
        device_context=device_context,
    )


class TimingMarginDiagnosisTests(unittest.TestCase):
    def test_voltage_probe_settles_before_strict_multi_window_thermal_gate(self):
        policy = TimingMarginPolicy(
            settling_windows=2,
            confirmation_windows=1,
            aba_verification_enabled=False,
        )
        tuner = controller(policy)
        probe = tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(probe.point, OperatingPoint(895, 1180))

        candidate = dict(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.94,
            collapsed=(),
            fan=96.0,
        )
        first = tuner.observe(
            observation(**candidate, temp=54.0, temp_slope=0.4),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 180.0,
        )
        second = tuner.observe(
            observation(**candidate, temp=54.5, temp_slope=0.3),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 360.0,
        )
        regression_warmup = tuner.observe(
            observation(**candidate, temp=54.8, temp_slope=0.2),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 540.0,
        )
        qualified = tuner.observe(
            observation(**candidate, temp=54.8, temp_slope=0.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 720.0,
        )

        self.assertEqual(first.action, "hold")
        self.assertEqual(second.action, "hold")
        self.assertEqual(regression_warmup.action, "hold")
        self.assertEqual(qualified.action, "qualified")
        floor = tuner.status()["learned_voltage_floors"][0]
        self.assertEqual(floor["voltage_mv"], 1180)
        self.assertGreaterEqual(len(floor["thermal_history"]), 2)

    def test_settling_never_suppresses_hard_temperature_headroom_gate(self):
        tuner = controller(
            TimingMarginPolicy(
                settling_windows=2,
                confirmation_windows=1,
            )
        )
        tuner.observe(
            observation(fan=96.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )

        decision = tuner.observe(
            observation(
                voltage=1180,
                actual_voltage=1172,
                hashrate=1750.0,
                error=0.1,
                domain_ratio=0.94,
                collapsed=(),
                fan=96.0,
                temp=60.0,
                temp_slope=0.1,
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 180.0,
        )

        self.assertEqual(decision.action, "rollback_derate")
        self.assertIn("ASIC requires 6.0C headroom", decision.reason)

    def test_timing_floor_requires_a_b_a_return_and_candidate_restore(self):
        tuner = controller(
            TimingMarginPolicy(
                settling_windows=0,
                confirmation_windows=1,
                aba_verification_enabled=True,
            )
        )
        tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        repaired = observation(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.94,
            collapsed=(),
        )

        return_to_a = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 180.0,
        )
        self.assertEqual(return_to_a.action, "return_to_baseline")
        self.assertEqual(return_to_a.point, OperatingPoint(895, 1175))

        restore_b = tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 360.0,
        )
        self.assertEqual(restore_b.action, "restore_candidate")
        self.assertEqual(restore_b.point, OperatingPoint(895, 1180))

        qualified = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 540.0,
        )
        self.assertEqual(qualified.action, "qualified")
        self.assertTrue(
            tuner.status()["learned_voltage_floors"][0]["aba_verified"]
        )

    def test_a_b_a_rejects_candidate_when_original_symptom_does_not_return(self):
        tuner = controller(
            TimingMarginPolicy(
                settling_windows=0,
                confirmation_windows=1,
                aba_verification_enabled=True,
            )
        )
        tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        repaired = observation(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.94,
            collapsed=(),
        )
        tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 180.0,
        )

        inconclusive = tuner.observe(
            observation(
                hashrate=1750.0,
                error=0.1,
                domain_ratio=0.94,
                collapsed=(),
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 360.0,
        )

        self.assertEqual(inconclusive.action, "aba_inconclusive")
        self.assertEqual(tuner.status()["learned_voltage_floors"], [])
        self.assertIn("did not reproduce", inconclusive.reason)

    def test_rejected_pair_uses_exponential_cooldown_and_frontier_handoff(self):
        policy = TimingMarginPolicy(
            retry_cooldown_seconds=3600,
            retry_max_cooldown_seconds=86400,
            retry_backoff_multiplier=4.0,
            bridge_handoff_failures=2,
        )
        tuner = controller(policy)
        blocked = OperatingPoint(940, 1200)
        live = observation(
            frequency=935,
            voltage=1200,
            actual_voltage=1193,
            hashrate=1840,
            expected=1907,
            error=0.5,
            domain_ratio=0.95,
            collapsed=(),
        )
        tuner._reject(blocked, live, "first", BASE_TIME)
        first = dict(tuner.rejected_pairs["940:1200"])
        tuner._reject(blocked, live, "second", BASE_TIME + 10)
        second = dict(tuner.rejected_pairs["940:1200"])

        self.assertEqual(first["cooldown_seconds"], 3600)
        self.assertEqual(second["cooldown_seconds"], 14400)
        frontier = tuner.lock_bridge_frontier(
            live.point,
            blocked,
            live,
            "repeated failure",
            now=BASE_TIME + 10,
        )
        self.assertIsNotNone(frontier)
        self.assertEqual(frontier["failures"], 2)
        self.assertEqual(
            tuner.active_bridge_frontier(live)["champion"],
            live.point.as_dict(),
        )

    def test_firmware_context_change_isolates_persisted_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            original = controller(
                store_path=path,
                device_context={"fingerprint": "firmware-a"},
            )
            original.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            self.assertGreater(original.status()["evidence_points"], 0)

            changed = controller(
                store_path=path,
                device_context={"fingerprint": "firmware-b"},
            )

            self.assertEqual(changed.status()["evidence_points"], 0)
            self.assertIn(
                "firmware/capability context changed",
                changed.status()["persistence_warning"],
            )

    def test_legacy_state_is_immediately_bound_to_verified_context(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            original = controller(store_path=path)
            original.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            with open(path, "r", encoding="utf-8") as handle:
                legacy_payload = json.load(handle)
            legacy_payload.pop("device_context", None)
            legacy_payload["version"] = 2
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(legacy_payload, handle)

            restored = controller(
                store_path=path,
                device_context={"fingerprint": "verified-firmware"},
            )

            self.assertGreater(restored.status()["evidence_points"], 0)
            self.assertIsNone(restored.status()["persistence_warning"])
            with open(path, "r", encoding="utf-8") as handle:
                rebound = json.load(handle)
            self.assertEqual(rebound["version"], 5)
            self.assertEqual(
                rebound["device_context"]["fingerprint"],
                "verified-firmware",
            )

    def test_pre_settling_rejections_cannot_lock_new_policy_frontier(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "timing.json")
            original = controller(store_path=path)
            original.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            original.observe(
                observation(
                    voltage=1180,
                    actual_voltage=1172,
                    temp_slope=0.3,
                ),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME + 180.0,
            )
            with open(path, "r", encoding="utf-8") as handle:
                legacy = json.load(handle)
            legacy["version"] = 4
            for rejected in legacy["rejected_pairs"].values():
                rejected.pop("rejection_policy_version", None)
            legacy["bridge_frontier"] = {
                "champion": {
                    "frequency_mhz": 890,
                    "voltage_mv": 1175,
                },
                "blocked_candidate": {
                    "frequency_mhz": 895,
                    "voltage_mv": 1175,
                },
                "failures": 3,
            }
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(legacy, handle)

            restored = controller(store_path=path)

            self.assertEqual(restored.status()["rejected_pairs"], [])
            self.assertIsNone(restored.status()["bridge_frontier"])
            with open(path, "r", encoding="utf-8") as handle:
                migrated = json.load(handle)
            self.assertEqual(migrated["version"], 5)
            self.assertTrue(
                all(
                    item["failures"] == 0
                    and item["superseded_failures"] >= 1
                    for item in migrated["rejected_pairs"].values()
                )
            )

    def test_near_zero_domain_justifies_same_frequency_voltage_probe(self):
        tuner = controller()
        decision = tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertTrue(decision.handled)
        self.assertEqual(decision.action, "voltage_probe")
        self.assertEqual(decision.point, OperatingPoint(895, 1180))
        self.assertIn("frequency is held constant", decision.reason)

    def test_high_errors_with_balanced_domains_justify_voltage_probe(self):
        tuner = controller()
        decision = tuner.observe(
            observation(
                frequency=900,
                hashrate=1700.0,
                expected=1836.0,
                error=4.5,
                domain_ratio=0.92,
                collapsed=(),
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(decision.point, OperatingPoint(900, 1180))
        self.assertEqual(decision.action, "voltage_probe")

    def test_voltage_is_never_added_without_independent_headroom(self):
        tuner = controller()
        decision = tuner.observe(
            observation(fan=96.0, temp=60.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(decision.action, "frequency_derate")
        self.assertEqual(decision.point, OperatingPoint(890, 1175))
        self.assertIn("ASIC requires 6.0C headroom", decision.reason)
        rejected_points = {
            (
                item["point"]["frequency_mhz"],
                item["point"]["voltage_mv"],
            )
            for item in tuner.status()["rejected_pairs"]
        }
        self.assertIn((895, 1175), rejected_points)

    def test_high_fan_duty_uses_small_probe_when_direct_headroom_is_healthy(self):
        policy = TimingMarginPolicy(
            voltage_step_mv=20,
            cooling_pressure_voltage_step_mv=5,
        )
        tuner = controller(policy)

        decision = tuner.observe(
            observation(fan=96.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )

        self.assertEqual(decision.action, "voltage_probe")
        self.assertEqual(decision.point, OperatingPoint(895, 1180))
        pressure = decision.details["voltage_safety"]["cooling_pressure"]
        self.assertTrue(pressure["active"])
        self.assertEqual(pressure["voltage_step_mv"], 5)

    def test_high_fan_duty_requires_healthy_tachometer(self):
        tuner = controller()
        decision = tuner.observe(
            observation(fan=99.0, fan_rpm=0.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )

        self.assertEqual(decision.action, "frequency_derate")
        self.assertIn("healthy fan tachometer", decision.reason)

    def test_cooling_pressure_power_gate_is_95_percent_of_hard_limit(self):
        tuner = controller()
        allowed = tuner.observe(
            observation(fan=96.0, power=41.7),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(allowed.action, "voltage_probe")
        self.assertEqual(
            allowed.details["voltage_safety"]["effective_limits"][
                "max_power_fraction"
            ],
            0.95,
        )

        blocked_tuner = controller()
        blocked = blocked_tuner.observe(
            observation(fan=96.0, power=41.9),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(blocked.action, "frequency_derate")
        self.assertIn("95% of limit", blocked.reason)

    def test_probe_that_loses_headroom_cools_down_origin_and_target(self):
        tuner = controller()
        probe = tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(probe.point, OperatingPoint(895, 1180))

        rollback = tuner.observe(
            observation(
                voltage=1180,
                actual_voltage=1172,
                fan=99.0,
                temp=60.0,
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        self.assertEqual(rollback.action, "rollback_derate")
        self.assertEqual(rollback.point, OperatingPoint(890, 1175))
        rejected_points = {
            (
                item["point"]["frequency_mhz"],
                item["point"]["voltage_mv"],
            )
            for item in tuner.status()["rejected_pairs"]
        }
        self.assertEqual(
            rejected_points,
            {(895, 1175), (895, 1180)},
        )

    def test_legacy_derating_state_recovers_missing_origin_cooldown(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "timing.json")
            tuner = controller(store_path=path)
            tuner.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME - 200.0,
            )
            tuner.observe(
                observation(
                    voltage=1180,
                    actual_voltage=1172,
                    fan=99.0,
                    temp=60.0,
                ),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            payload["derating"].pop("origin_point", None)
            payload["rejected_pairs"].pop("895:1175", None)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)

            restored = controller(store_path=path)
            rejected_points = {
                (
                    item["point"]["frequency_mhz"],
                    item["point"]["voltage_mv"],
                )
                for item in restored.status()["rejected_pairs"]
            }
            self.assertEqual(
                rejected_points,
                {(895, 1175), (895, 1180)},
            )
            self.assertEqual(
                restored.status()["derating"]["origin_point"],
                OperatingPoint(895, 1175).as_dict(),
            )

    def test_domain_recovery_requires_repeated_qualified_windows(self):
        tuner = controller()
        first = tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(first.point, OperatingPoint(895, 1180))

        repaired = observation(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.94,
            collapsed=(),
        )
        confirming = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        self.assertEqual(confirming.action, "hold")
        self.assertEqual(tuner.status()["phase"], "voltage_confirm")

        qualified = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 400.0,
        )
        self.assertEqual(qualified.action, "qualified")
        self.assertEqual(
            tuner.minimum_voltage_for_frequency(900, BASE_TIME + 400.0),
            1180,
        )
        self.assertEqual(
            tuner.status()["learned_voltage_floors"][0]["voltage_mv"], 1180
        )

    def test_cooling_pressure_adds_a_probe_confirmation_window(self):
        tuner = controller()
        first = tuner.observe(
            observation(fan=96.0),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(first.point, OperatingPoint(895, 1180))

        repaired = observation(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.94,
            collapsed=(),
            fan=96.0,
        )
        first_confirmation = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        second_confirmation = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 400.0,
        )
        qualified = tuner.observe(
            repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 600.0,
        )

        self.assertEqual(first_confirmation.action, "hold")
        self.assertEqual(second_confirmation.action, "hold")
        self.assertEqual(qualified.action, "qualified")

    def test_requested_voltage_must_change_actual_vcore_before_qualification(self):
        policy = TimingMarginPolicy(
            max_no_improvement_steps=0,
            confirmation_windows=1,
        )
        tuner = controller(policy)
        tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        apparently_repaired = observation(
            voltage=1180,
            actual_voltage=1167,
            hashrate=1750.0,
            error=0.1,
            domain_ratio=0.95,
            collapsed=(),
        )
        decision = tuner.observe(
            apparently_repaired,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        self.assertEqual(decision.action, "rollback_derate")
        self.assertEqual(decision.point, OperatingPoint(890, 1175))
        comparison = decision.details["comparison"]
        self.assertFalse(comparison["actual_voltage_change_verified"])

    def test_ineffective_probe_rolls_back_and_blacklists_pair(self):
        policy = TimingMarginPolicy(
            max_no_improvement_steps=0,
            confirmation_windows=1,
            retry_cooldown_seconds=3600,
        )
        tuner = controller(policy)
        tuner.observe(
            observation(),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        failed = observation(
            voltage=1180,
            actual_voltage=1172,
            hashrate=1340.0,
            error=0.0,
            domain_ratio=0.0,
            collapsed=(3,),
        )
        decision = tuner.observe(
            failed,
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        self.assertEqual(decision.action, "rollback_derate")
        self.assertEqual(decision.point, OperatingPoint(890, 1175))
        self.assertTrue(tuner.status()["rejected_pairs"])

    def test_learned_floor_and_evidence_survive_restart(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "timing.json")
            policy = TimingMarginPolicy(confirmation_windows=1)
            first = controller(policy, path)
            first.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            first.observe(
                observation(
                    voltage=1180,
                    actual_voltage=1172,
                    hashrate=1750.0,
                    error=0.1,
                    domain_ratio=0.95,
                    collapsed=(),
                ),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME + 200.0,
            )

            restored = controller(policy, path)
            self.assertEqual(
                restored.minimum_voltage_for_frequency(
                    1000, BASE_TIME + 300.0
                ),
                1180,
            )
            self.assertGreater(restored.status()["evidence_points"], 0)

    def test_in_progress_voltage_trial_survives_controller_restart(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "timing.json")
            policy = TimingMarginPolicy(confirmation_windows=1)
            first = controller(policy, path)
            probe = first.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            self.assertEqual(probe.point, OperatingPoint(895, 1180))

            restored = TimingMarginController(
                policy,
                min_frequency=575,
                max_frequency=1200,
                min_voltage=1175,
                max_voltage=1340,
                frequency_step_mhz=5,
                max_temperature_c=65.0,
                max_power_w=44.0,
                max_vr_temperature_c=89.0,
                max_error_pct=1.0,
                initial_point=OperatingPoint(895, 1180),
                store_path=path,
            )
            self.assertIsNotNone(restored.status()["active_trial"])
            qualified = restored.observe(
                observation(
                    voltage=1180,
                    actual_voltage=1172,
                    hashrate=1750.0,
                    error=0.1,
                    domain_ratio=0.95,
                    collapsed=(),
                ),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME + 200.0,
            )
            self.assertEqual(qualified.action, "qualified")
            self.assertEqual(
                restored.minimum_voltage_for_frequency(
                    900, BASE_TIME + 200.0
                ),
                1180,
            )

    def test_candidate_guard_prepares_learned_floor_before_frequency_change(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "timing.json")
            policy = TimingMarginPolicy(confirmation_windows=1)
            tuner = controller(policy, path)
            tuner.observe(
                observation(),
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME,
            )
            healthy = observation(
                voltage=1180,
                actual_voltage=1172,
                hashrate=1750.0,
                error=0.1,
                domain_ratio=0.95,
                collapsed=(),
            )
            tuner.observe(
                healthy,
                active_mode=True,
                can_adjust=True,
                now=BASE_TIME + 200.0,
            )
            lower_voltage_current = observation(
                frequency=890,
                voltage=1175,
                actual_voltage=1167,
                hashrate=1720.0,
                expected=1815.0,
                error=0.1,
                domain_ratio=0.90,
                collapsed=(),
            )
            review = tuner.review_candidate(
                lower_voltage_current,
                OperatingPoint(900, 1175),
                now=BASE_TIME + 400.0,
            )
            self.assertTrue(review["allowed"])
            self.assertTrue(review["redirected"])
            self.assertEqual(review["point"], OperatingPoint(890, 1180))

    def test_live_high_fan_point_incrementally_prepares_learned_floor(self):
        tuner = controller()
        tuner.learned_floors["885"] = {
            "frequency_mhz": 885,
            "voltage_mv": 1190,
            "qualified_at_epoch": BASE_TIME - 100.0,
            "expires_at_epoch": BASE_TIME + 3600.0,
        }
        live = observation(
            frequency=880,
            voltage=1175,
            actual_voltage=1167,
            hashrate=1770.87,
            expected=1819.0,
            error=0.35,
            domain_ratio=0.949,
            collapsed=(),
            fan=99.645,
            fan_rpm=11000.0,
            power=29.014,
            temp=57.691,
            vr_temp=69.0,
            temp_slope=-0.004757,
            vr_slope=0.0,
            outdoor=28.6,
        )

        review = tuner.review_candidate(
            live,
            OperatingPoint(885, 1175),
            now=BASE_TIME,
        )

        self.assertTrue(review["allowed"])
        self.assertTrue(review["redirected"])
        self.assertEqual(review["point"], OperatingPoint(880, 1180))
        self.assertTrue(review["safety"]["cooling_pressure"]["active"])
        self.assertTrue(review["safety"]["eligible"])

    def test_failed_pair_cooldown_prevents_the_old_frequency_oscillation(self):
        policy = TimingMarginPolicy(
            max_no_improvement_steps=0,
            confirmation_windows=1,
            retry_cooldown_seconds=3600,
        )
        tuner = controller(policy)
        first = tuner.observe(
            observation(frequency=895, voltage=1175),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME,
        )
        self.assertEqual(first.point, OperatingPoint(895, 1180))

        failed = tuner.observe(
            observation(
                frequency=895,
                voltage=1180,
                actual_voltage=1172,
                hashrate=1340.0,
                domain_ratio=0.0,
                collapsed=(3,),
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 200.0,
        )
        self.assertEqual(failed.point, OperatingPoint(890, 1175))

        tuner.observe(
            observation(
                frequency=890,
                voltage=1175,
                hashrate=1720.0,
                expected=1815.0,
                error=0.1,
                domain_ratio=0.92,
                collapsed=(),
            ),
            active_mode=True,
            can_adjust=True,
            now=BASE_TIME + 400.0,
        )
        review = tuner.review_candidate(
            observation(
                frequency=890,
                voltage=1175,
                hashrate=1720.0,
                expected=1815.0,
                error=0.1,
                domain_ratio=0.92,
                collapsed=(),
            ),
            OperatingPoint(895, 1175),
            now=BASE_TIME + 500.0,
        )
        self.assertFalse(review["allowed"])
        self.assertIn("cooling down", review["reason"])


if __name__ == "__main__":
    unittest.main()
